"""Every `hotato ...` command the docs teach must parse against the real CLI.

A mutation test on 9 Dec 2026 put a made-up `hotato replay --contracts ...
--agent ...` into README shell block 6: make ready, gen-check and the full
suite all passed. This test reads every shell block in README.md,
README.pypi.md and docs/ (docs/retired/ teaches retired commands on purpose)
and checks each `hotato` line against the capability manifest that `hotato
describe` prints: the subcommand exists and every --flag is one it accepts.
It reuses scripts/truth_check.py's parser, so the live-site check and this
offline check judge a command the same way.

KNOWN_DRIFT is a ratchet. A new wrong line fails; a listed line that is fixed
or removed also fails, so the list only shrinks. Fix the doc, then delete its
entry. The manifest check below is supplemented by a routed parse of
all Markdown examples: the front-door manifest alone misses bad operands,
retired commands, and flags on the wrong delegated parser.
"""

import contextlib
import glob
import importlib.util
import io
import os
import re
import shlex

from hotato import capture, cli, retire

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FENCE = re.compile(r"^[ \t]*```(?:bash|sh|shell|console)[ \t]*\n(.*?)^[ \t]*```",
                   re.S | re.M)

# (file, full normalised command: whitespace collapsed, line continuations joined)
KNOWN_DRIFT = set()


def _truth_check():
    path = os.path.join(ROOT, "scripts", "truth_check.py")
    spec = importlib.util.spec_from_file_location("hotato_truth_check", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _doc_files():
    files = ["README.md", "README.pypi.md"]
    # Keys use forward slashes on every OS, so the allow-list and the
    # docs/retired/ skip also match on Windows.
    files += sorted(os.path.relpath(p, ROOT).replace(os.sep, "/") for p in
                    glob.glob(os.path.join(ROOT, "docs", "**", "*.md"), recursive=True))
    return [f for f in files if not f.startswith("docs/retired/")]


def _commands(tc, rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        text = fh.read()
    for m in FENCE.finditer(text):
        block = re.sub(r"\\\n\s*", " ", m.group(1))
        for line in block.splitlines():
            cmd = tc.normalize(line.strip())
            if not cmd:
                continue
            # The first command of a pipeline or chain is the hotato one.
            cmd = " ".join(re.split(r"\s(?:\||&&|;|>|2>)\s?", cmd)[0].split())
            try:
                tokens = shlex.split(cmd)[1:]
            except ValueError:
                continue
            # Printed output ("hotato check: file.wav ...") and placeholders
            # like <yield|hold> are not commands to parse.
            if not tokens or tokens[0].endswith(":") or any("|" in t for t in tokens):
                continue
            yield cmd, tokens


# Read fenced examples (including plain fences, transcripts and workflow
# steps) and inline spans, including spans wrapped onto the next line.
_CODE = re.compile(r'^[ \t]*```[^\n`]*\n(.*?)^[ \t]*```|`([^`]+)`', re.M | re.S)
# Headers and messages in captured output, not shell commands.
_OUTPUT = re.compile(r'hotato (?:[\w-]+:|\[single\]|\[suite\]|check --rank \[run |'
                     r'check --(?:trust-only|rank):|release compare:|simulate pack:|'
                     r'ui · |suite run is offline |demo: |vapi health: |(?:\w+ ){1,2}was removed )')


def _examples(tc, text):
    for match in _CODE.finditer(text):
        inline = match[2] is not None
        number = text.count('\n', 0, match.start()) + (1 if inline else 2)
        lines = [match[2]] if inline else re.split(r'(?<!\\)\n', match[1])
        for raw in lines:
            line = number
            number += raw.count('\n') + 1
            s = ' '.join(raw.replace('\\\n', ' ').split())
            if not inline:
                # Some transcripts quote runnable next steps. Others print
                # the label command followed by a parenthetical explanation.
                for quoted in re.findall(r'`(hotato [^`]+)`', s):
                    yield line, True, quoted
                hint = re.search(r'label with: (hotato .+?)(?: \(use |$)', s)
                if hint:
                    yield line, False, hint[1]
                # Credential examples also give a command as an alternative.
                alternative = re.search(r'# (?:or: |[^#]+ / )(hotato .+)$', s)
                if alternative:
                    yield line, False, alternative[1]
            if s.startswith('#') or (not inline and _OUTPUT.match(s)):
                continue
            if s == 'voice tested | hotato 12/12 pass':  # rendered badge text
                continue
            # YAML steps, shell prompts, environment assignments and chains.
            s = re.sub(r'^(?:- )?(?:run|inspect|label|run one with): ', '', s)
            for part in re.split(r'\s+(?:&&|\|\||\|)\s+|;\s+', s):
                part = re.sub(r'^(?:\$ )?(?:\w+=\S+ )*', '', part)
                cmd = tc.normalize(part)
                if cmd and not (not inline and _OUTPUT.match(cmd)):
                    yield line, inline, re.split(r'\s+\d*>>?', cmd)[0]


# Inline cross-references name options, not complete invocations. Supply
# the omitted operands for these exact fragments; still parse every flag.
_SUFFIX = {
    'scan --from': 'vapi', 'scan --stereo': 'call.wav',
    'check --trust-only': 'call.wav', 'check --explain': 'result.json',
    'check --platform': 'vapi', 'cloud push --url URL': 'report.json',
    'contract create --stereo': 'call.wav --expect yield --out contracts --id example',
    'contract create --mono call.wav --diarize': '--expect yield --out contracts --id example',
    'contract verify --format json': 'contracts', 'contract verify --junit': 'report.xml contracts',
    'contract verify --replay --agent TARGET': 'contracts',
    'pin --inspect': 'bundle', 'pin --promote': 'candidates.json#1 --expect yield',
    'prove --badge': 'proof.json', 'prove --contracts': 'contracts',
    'prove --tolerances': 'limits.yaml --before old.json --after new.json',
    'judge assert --assertions': 'assertions.json', 'judge run --metrics': 'metrics.py',
    'judge run --rubrics': 'rubrics.yaml', 'simulate --chat': 'URL', 'simulate --persona': 'FILE',
    'prove --ab ...': '--contracts contracts --agent-a demo --agent-b demo',
}


def _argv(cmd, inline):
    args = cmd.removeprefix('hotato ')
    if inline and args in _SUFFIX:
        args = args.removesuffix(' ...') + ' ' + _SUFFIX[args]
    # Optional groups in synopses are tested with the option present.
    args = re.sub(r'\[(--[^]]+)\]', r'\1', args)
    args = re.sub(r'\$\{\{[^}]+}}', 'ID', args)  # workflow expression: one value
    args = args.replace('<file or folder>', 'input').replace('<new id>', 'id')
    if inline and args == 'prove --before --after':
        args = 'prove --before old.json --after new.json'
    # Paths like <file> parse literally. Only typed/choice operands and
    # general command templates need stand-ins.
    values = {
        # Stack, importer and help templates need registered names.
        '<stack>': 'vapi', 'STACK': 'vapi', '<platform>': 'vapi', '<name>': 'vapi',
        '<tool>': 'roark', '<vendor>': 'roark', 'S': 'vapi', '<command>': 'check',
        # Times and counts are parsed as numbers.
        'T': '2', 'SECONDS': '2', '<sec>': '2', '<t>': '2', 'N': '1',
        # Synopses show alternatives; use one legal value per slot.
        '<yield|hold>': 'yield', 'yield|hold': 'yield',
        'firing|resolved': 'firing', 'hash/verify': 'hash',
    }
    if args == '...':  # generic installation/usage template
        return ['--help']
    return [values.get(a, a) for a in shlex.split(args)]


def _parse_example(parser, rel, inline, cmd):
    if rel == 'docs/CONTRIBUTING-PACKAGES.md' and cmd in ('hotato greet ana', 'hotato NAME'):
        return  # hypothetical third-party commands defined in that tutorial
    a = _argv(cmd, inline)
    if a[:1] == ['--no-attribution']:
        a = a[1:]  # global option handled by main before routing
    if a == ['./recordings']:
        a = ['analyze', *a]  # bare directory shortcut, absent on CI
    gone = retire.removed_notice(a)
    if gone:
        if rel == 'docs/RETIRED.md' and ' '.join(a) in {r.old for r in retire.REMOVED}:
            return  # the removed-name column, not the replacement column
        return gone
    if inline and tuple(a) == retire.resolve_path(parser, a):
        return  # command name in prose; no operands or options to validate
    # argparse exits early at help/version and would miss a later typo.
    if any(t in ('--help', '-h', '--version') for t in a) and len(a) != len(retire.resolve_path(parser, a)) + 1:
        return 'help/version must follow the command name alone'
    routed = retire.fold(parser, a) or a
    err = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
        try:
            args = parser.parse_args(routed)
            # scan handles the later adapters itself, after the alias router.
            if routed[:1] == ['scan'] and hasattr(args, 'from'):
                if getattr(args, 'from') not in capture.PLATFORM_MODULES:
                    return 'unsupported scan stack'
        except SystemExit as exc:
            if exc.code:
                return err.getvalue().strip().splitlines()[-1]


def _parse_errors():
    parser = cli.build_parser(entry_points=False)
    tc = _truth_check()
    for rel in _doc_files():
        with open(os.path.join(ROOT, rel), encoding='utf-8') as fh:
            for line, inline, cmd in _examples(tc, fh.read()):
                try:
                    error = _parse_example(parser, rel, inline, cmd)
                except ValueError as exc:
                    error = str(exc)
                if error:
                    yield f'{rel}:{line}: `{cmd}`: {error}'


def _problems():
    tc = _truth_check()
    index = tc.command_index(cli.build_capability_manifest(entry_points=False))
    found = {}
    for rel in _doc_files():
        for cmd, tokens in _commands(tc, rel):
            name, rest = tc.resolve(tokens, index)
            why = ("no such subcommand" if name is None
                   else "; ".join(tc.parse_problems(name, rest, index)))
            if why:
                found[(rel, cmd)] = f"{rel}: `{cmd}`: {why}"
    return found


def test_docs_teach_only_commands_and_flags_the_cli_accepts():
    found = _problems()
    new = sorted(v for k, v in found.items() if k not in KNOWN_DRIFT)
    new.extend(_parse_errors())
    assert not new, ("docs teach commands or flags the CLI rejects "
                     "(fix the doc, or the CLI):\n  " + "\n  ".join(new))


def test_a_new_bad_flag_on_an_allow_listed_command_is_caught():
    # Keyed on the full command, so appending a bad flag to a listed line is a
    # new key and cannot hide behind the listed entry's first 60 characters.
    # The listed line is a stand-in (longer than 60 characters), so the check
    # holds however short or empty KNOWN_DRIFT gets.
    tc = _truth_check()
    index = tc.command_index(cli.build_capability_manifest(entry_points=False))
    rel = "docs/REPORTS.md"
    listed = "hotato check call.wav --onset 3 --expect yield --format md --out report.md"
    allowed = KNOWN_DRIFT | {(rel, listed)}
    mutant = listed + " --no-such-flag-xyz"
    assert (rel, mutant) not in allowed
    assert mutant[:60] == listed[:60]
    name, rest = tc.resolve(shlex.split(mutant)[1:], index)
    assert "no-such-flag-xyz" in "; ".join(tc.parse_problems(name, rest, index))
    # and the found-key logic treats it as new
    found = {(rel, mutant): "x"}
    assert [k for k in found if k not in allowed]


def test_known_drift_list_only_shrinks():
    fixed = sorted(KNOWN_DRIFT - set(_problems()))
    assert not fixed, ("these KNOWN_DRIFT entries no longer occur; delete them "
                       "from the list:\n  " + "\n  ".join(map(str, fixed)))


def test_the_check_catches_a_made_up_command():
    # The 9 Dec mutant, kept as a canary: if this ever passes, the check is blind.
    tc = _truth_check()
    index = tc.command_index(cli.build_capability_manifest(entry_points=False))
    for line, bad in [
        ("hotato replay --contracts contracts --agent 'cmd:python a.py'", True),
        ("hotato check call.wav --no-such-flag", True),
        ("hotato check --demo --platform vapi", False),
        ("uvx --from hotato hotato prove --contracts contracts", False),
    ]:
        name, rest = tc.resolve(shlex.split(tc.normalize(line))[1:], index)
        is_bad = name is None or bool(tc.parse_problems(name, rest, index))
        assert is_bad is bad, line

    # Check the extraction and routing together: a removed command can still
    # have an internal parser, check --rank delegates before parsing and
    # --otel takes a file only on the scored report route.
    parser = cli.build_parser(entry_points=False)
    text = ("Try `hotato fixture\ncreate` or `hotato check call.wav --rank --fail-on critical`.\n"
            "```bash\nhotato check call.wav --otel trace.json\n```\n"
            "```yaml\n- run: hotato check --demo --made-up\n```\n")
    cases = list(_examples(tc, text))
    assert len(cases) == 4
    for _, inline, cmd in cases:
        assert _parse_example(parser, "README.md", inline, cmd), cmd
