"""``hotato describe``: the generated capability manifest, and the uniform
``Exit codes:`` epilog every subparser now carries.

Machine-drivability surface: an agent should be able to learn the WHOLE CLI
(every subcommand, its args, its exit codes, the schema URLs) from one call
instead of scraping --help across ~18 subparsers. Pinned here:

  * `hotato describe --format json` emits one deterministic manifest that
    covers every subcommand (including the nested ``benchmark compare`` /
    ``fixture create``) and the two schema URLs;
  * `hotato describe --format text` is a readable summary of the same data;
  * every subparser's --help carries an "Exit codes:" line, templated from
    the single `_EXIT_CODES` source of truth so the epilog and the manifest
    can never say something different.
"""

import argparse
import json
from importlib import resources

from hotato import cli, commands

# The full set of dotted subcommand names build_parser() defines today
# (top-level, plus the two nested ones). Kept explicit so a test failure
# names exactly what went missing, rather than just a count mismatch.
_ALL_SUBCOMMANDS = [
    # The five public commands.
    "check", "pin", "scan", "prove", "init", "init starter", "init ci",
    # Hidden commands the public ones route into (check --demo --all -> demo,
    # check --rank -> investigate, scan --from -> sweep, ...). Typed directly,
    # each prints its one removal line (hotato.retire.REMOVED).
    "run", "setup", "sweep", "report", "export", "demo", "badge",
    "diagnose", "plan", "explain", "compare", "gauntlet", "gauntlet badge",
    "trust", "candidate", "candidate hash", "candidate verify", "investigate",
    "baseline", "baseline check",
    "vapi", "vapi health", "retell", "retell health", "bland", "bland health",
    "synthflow", "synthflow health", "millis", "millis health",
    "twilio", "twilio health", "telnyx", "telnyx health",
    "elevenlabs", "elevenlabs health", "cartesia", "cartesia health",
    # Hidden commands that still run as typed (retire.EXEMPT) or are tooling.
    "connect", "analyze", "describe",
    "contract", "contract create", "contract verify",
    "contract inspect", "contract pack", "contract unpack",
    "record", "record render", "record verify",
    "pr", "pr comment",
]


def _iter_subparsers(parser, prefix=""):
    """Yield (dotted_name, subparser) for every subparser build_parser()
    defines, recursing into nested subparsers (benchmark compare, fixture
    create)."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                full = f"{prefix} {name}".strip()
                yield full, sub
                yield from _iter_subparsers(sub, full)


# --- describe --format json ---------------------------------------------

def test_describe_json_covers_every_subcommand(capsys):
    code = cli._dispatch(["describe", "--format", "json"])
    assert code == 0
    manifest = json.loads(capsys.readouterr().out)

    names = set()

    def _collect(cmds):
        for c in cmds:
            names.add(c["name"])
            _collect(c.get("subcommands", []))

    _collect(manifest["subcommands"])
    typed = cli._PUBLIC_SURFACE | cli._HIDDEN_COMMANDS
    # commands packages register (hotato.commands) are listed too; this pins the built-ins
    registered = commands.registered_names()
    assert registered <= {n.split()[0] for n in names}
    builtins = {n for n in names if n.split()[0] not in registered}
    assert builtins == {n for n in _ALL_SUBCOMMANDS if n.split()[0] in typed}


def test_describe_json_top_level_fields(capsys):
    from hotato import __version__

    code = cli._dispatch(["describe", "--format", "json"])
    assert code == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["tool"] == "hotato"
    assert manifest["version"] == __version__
    assert manifest["schemas"]["envelope"] == "https://hotato.dev/schema/envelope.v1.json"
    assert manifest["schemas"]["error"] == "https://hotato.dev/schema/error.v1.json"


def test_describe_json_schema_urls_match_the_shipped_schema_files(capsys):
    code = cli._dispatch(["describe", "--format", "json"])
    manifest = json.loads(capsys.readouterr().out)

    def _schema_id(filename):
        return json.loads(
            resources.files("hotato").joinpath("schema", filename)
            .read_text(encoding="utf-8")
        )["$id"]

    assert manifest["schemas"]["envelope"] == _schema_id("envelope.v1.json")
    assert manifest["schemas"]["envelope_v2"] == _schema_id("envelope.v2.json")
    assert manifest["schemas"]["error"] == _schema_id("error.v1.json")


def test_describe_json_every_command_has_args_and_purpose(capsys):
    code = cli._dispatch(["describe", "--format", "json"])
    manifest = json.loads(capsys.readouterr().out)

    def _check(cmds):
        for c in cmds:
            assert isinstance(c["args"], list)
            assert c["purpose"]  # non-empty
            for a in c["args"]:
                assert set(a) >= {"name", "type", "required", "default", "help"}
                assert a["type"] in ("str", "int", "float", "bool") or a["type"].startswith("list[")
            _check(c.get("subcommands", []))

    _check(manifest["subcommands"])


def test_describe_json_nested_subcommands_are_walked(capsys):
    code = cli._dispatch(["describe", "--format", "json"])
    manifest = json.loads(capsys.readouterr().out)
    init = next(c for c in manifest["subcommands"] if c["name"] == "init")
    assert {s["name"] for s in init["subcommands"]} == {"init starter", "init ci"}
    contract = next(c for c in manifest["subcommands"] if c["name"] == "contract")
    assert {s["name"] for s in contract["subcommands"]} >= {"contract create",
                                                            "contract verify"}


def test_describe_json_exit_codes_present_for_every_command_that_has_them(capsys):
    code = cli._dispatch(["describe", "--format", "json"])
    manifest = json.loads(capsys.readouterr().out)

    def _flat(cmds):
        for c in cmds:
            yield c
            yield from _flat(c.get("subcommands", []))

    registered = {c.name: c for c in commands.discover()}
    flat = list(_flat(manifest["subcommands"]))
    # a registered command (hotato.commands) states its own codes on its Command
    for c in flat:
        if c["name"] in registered:
            assert [(e["code"], e["meaning"]) for e in c["exit_codes"]] \
                == list(registered[c["name"]].exit_codes)
    by_name = {c["name"]: c for c in flat if c["name"].split()[0] not in registered}
    assert set(by_name) <= set(cli._EXIT_CODES)
    assert set(cli._EXIT_CODES) == set(_ALL_SUBCOMMANDS)
    for name, codes in cli._EXIT_CODES.items():
        if name not in by_name:
            continue
        manifest_codes = by_name[name]["exit_codes"]
        assert [(e["code"], e["meaning"]) for e in manifest_codes] == list(codes)


def test_describe_json_classifies_every_top_level_command_by_surface(capsys):
    """Every top-level command carries its surface: "public" (the five in
    --help) or "hidden" (runs as typed, not listed)."""
    cli._dispatch(["describe", "--format", "json"])
    manifest = json.loads(capsys.readouterr().out)

    surfaces = {c["name"]: c for c in manifest["subcommands"]}
    assert {c["surface"] for c in surfaces.values()} == {"public", "hidden"}
    listed = cli._PUBLIC_SURFACE | {c.name for c in commands.discover() if c.listed}
    for name, c in surfaces.items():
        assert c["canonical"] == name
        assert (c["surface"] == "public") == (name in listed), name
    assert {n for n, c in surfaces.items() if c["surface"] == "public"} == listed

def test_describe_json_carries_the_stability_statement(capsys):
    cli._dispatch(["describe", "--format", "json"])
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["stability"] == " ".join(cli._STABILITY_STATEMENT.split())


def test_describe_json_is_deterministic(capsys):
    cli._dispatch(["describe", "--format", "json"])
    first = capsys.readouterr().out
    cli._dispatch(["describe", "--format", "json"])
    second = capsys.readouterr().out
    assert first == second


# --- describe --format text ----------------------------------------------

def test_describe_text_is_readable_and_deterministic(capsys):
    code = cli._dispatch(["describe"])
    assert code == 0
    first = capsys.readouterr().out
    assert "hotato" in first
    assert "hotato lab" not in first
    # Public commands render at the top level, unprefixed.
    assert "hotato check" in first
    assert "hotato pin" in first
    assert "exit codes:" in first

    cli._dispatch(["describe", "--format", "text"])
    second = capsys.readouterr().out
    assert first == second


# --- every subparser carries a uniform "Exit codes:" epilog ---------------

def test_every_subparser_help_has_an_exit_codes_epilog():
    # the built-ins; a registered command's epilog is its own package's (hotato.commands)
    parser = cli.build_parser(include_registered=False)
    seen = set()
    for name, sub in _iter_subparsers(parser):
        seen.add(name)
        help_text = sub.format_help()
        assert "Exit codes:" in help_text, f"{name!r} --help has no Exit codes: epilog"
    assert seen == set(_ALL_SUBCOMMANDS)


def test_exit_codes_epilog_matches_the_single_source_of_truth():
    for name in _ALL_SUBCOMMANDS:
        epilog = cli._exit_codes_epilog(name)
        assert epilog.startswith("Exit codes: ")
        for code, meaning in cli._EXIT_CODES[name]:
            assert f"{code} = {meaning}" in epilog
