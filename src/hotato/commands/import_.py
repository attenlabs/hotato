"""``hotato import <vendor>``: bring a voice-agent test library from Bluejay,
Roark, Coval, Vapi, ElevenLabs or Cekura into the files ``hotato simulate``,
``hotato suite run`` and ``hotato judge`` read. The engine is
:mod:`hotato.importers`; this module only parses arguments and prints."""

from __future__ import annotations

from hotato.commands import Command

VENDORS = ("bluejay", "roark", "coval", "vapi", "elevenlabs", "cekura")


def configure(p) -> None:
    p.add_argument("vendor", choices=VENDORS, help="the tool the tests come from")
    p.add_argument("file", nargs="?", default=None, metavar="FILE|DIR",
                   help="the vendor's export: a file, or a directory read recursively")
    p.add_argument("--api", action="store_true",
                   help="fetch with the vendor's documented read API, using the key in its "
                        "environment variable (see docs/IMPORT.md); the key is sent only to "
                        "the vendor's API host and never printed")
    p.add_argument("--id", dest="ids", action="append", default=None, metavar="ID",
                   help="with --api: limit to this suite / simulation / test set / test id "
                        "(repeatable); default: every one the key can list")
    p.add_argument("--base-url", default=None, metavar="URL",
                   help="with --api: the vendor API base URL (a regional or self-hosted "
                        "endpoint; https, or http only to localhost)")
    p.add_argument("--out", default=None, metavar="DIR",
                   help="output directory (default: hotato-tests/<vendor>)")
    p.add_argument("--force", action="store_true",
                   help="overwrite files an earlier import wrote in --out")
    p.add_argument("--format", choices=("text", "json"), default="text",
                   help="output format (default text); json prints the import report")


def run(args) -> int:
    from hotato import errors as _errors
    from hotato import importers as _imp

    report = _imp.run_import(args.vendor, file=args.file, api=args.api, ids=args.ids,
                             out=args.out, force=args.force, base_url=args.base_url)
    if args.format == "json":
        print(_errors.safe_json_dumps(dict(
            report, tool=_errors.TOOL, schema_version=_errors.SCHEMA_VERSION), indent=2))
    else:
        print(_imp.render_summary(report), end="")
    return 0


COMMAND = Command(
    name="import",
    help="bring tests from Bluejay, Roark, Coval, Vapi, ElevenLabs or Cekura into hotato",
    description=(
        "Read a vendor's exported tests (a file or directory you already hold: the default, "
        "offline) or fetch them with --api using your own key from the vendor's environment "
        "variable, and write them as the files today's commands run: one scenario per test "
        "under scenarios/ (hotato simulate), one conversation-test per test under tests/ "
        "listed in suite.json (hotato suite run), the test's success criteria as a rubrics "
        "file under checks/ (hotato judge run --rubrics), persona files under personas/ "
        "(hotato simulate --persona), vendor regex and exact-text checks in assertions.json "
        "(hotato judge assert) and model-judged metrics in rubrics.json (hotato judge run). "
        "Every source field with no hotato equivalent is listed in import-report.json with "
        "its value and the reason; nothing is dropped silently. A test with no success "
        "condition is written under incomplete/ with the reason. A source that describes the "
        "caller but gives no words for it becomes a scenario with an empty opening line, and "
        "the output names the file and field to fill. hotato suite run is offline and never "
        "contacts your agent; hotato check CALL.wav and hotato simulate --chat do test it. "
        "Field maps: docs/IMPORT.md."),
    configure=configure, run=run,
    epilog=("Examples:\n"
            "  hotato import bluejay bluejay/ --out tests/hotato\n"
            "  hotato import coval test-set.csv\n"
            "  VAPI_API_KEY=... hotato import vapi --api --id SUITE_ID\n"
            "  hotato simulate hotato-tests/vapi/scenarios/001-NAME.scenario.json --chat URL"),
    exit_codes=((0, "the tests were mapped and written, with import-report.json listing "
                    "every field that did not map"),
                (2, "refused: an unknown vendor, neither or both of FILE and --api, an "
                    "unreadable or malformed export, --api with no key, an API error, no "
                    "tests found, or an --out that already holds files without --force")),
    examples=("hotato import coval test-set.csv --out hotato-tests/coval",
              "hotato import vapi --api --id SUITE_ID"),
)
