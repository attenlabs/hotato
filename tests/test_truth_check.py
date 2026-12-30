"""scripts/truth_check.py: the pure parts (no network, no install)."""
import importlib.util
import os

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPT = os.path.join(_REPO_ROOT, "scripts", "truth_check.py")


def _load():
    spec = importlib.util.spec_from_file_location("truth_check", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tc = _load()

MANIFEST = {"version": "1.24.0", "subcommands": [
    {"name": "check", "args": [{"name": "--demo"}, {"name": "--format", "choices": ["text", "json"]}]},
    {"name": "contract", "args": [], "subcommands": [
        {"name": "contract verify", "args": [{"name": "--junit"}]}]},
    {"name": "monitor", "args": [], "subcommands": [
        {"name": "monitor run", "args": [{"name": "--stack", "choices": ["vapi", "retell"]}]}]},
    {"name": "record", "args": [], "subcommands": [{"name": "record verify", "args": []}]},
]}


def test_normalize_reads_the_printed_forms_as_one_hotato_line():
    assert tc.normalize("$ hotato check --demo") == "hotato check --demo"
    assert tc.normalize("uvx hotato doctor") == "hotato doctor"
    assert tc.normalize('uvx --from "hotato[mcp]" hotato check') == "hotato check"
    assert tc.normalize("uvx --from hotato==1.22.0 hotato record verify r.json") == "hotato record verify r.json"
    assert tc.normalize("hotato contract verify contracts \\\n    --junit x.xml") == \
        "hotato contract verify contracts --junit x.xml"
    assert tc.normalize("hotato prove --contracts contracts   # exit 1 by design") == \
        "hotato prove --contracts contracts"
    assert tc.normalize("hotato contract verify contracts \\") == "hotato contract verify contracts"
    for not_ours in ("pip install hotato", "check", "hotato", "docker compose up -d",
                     'uvx --from "hotato[mcp]" hotato-mcp'):
        assert tc.normalize(not_ours) is None


def test_redirects_are_run_and_other_shell_is_skipped():
    assert tc.split_redirect("hotato run --suite barge-in --format json > base.json") == \
        ("hotato run --suite barge-in --format json", "base.json")
    assert tc.split_redirect("hotato capture --stack vapi --call-id <id>") == \
        ("hotato capture --stack vapi --call-id <id>", None)
    assert tc.split_redirect("hotato run x | jq .")[0] is None
    assert tc.split_redirect("hotato a && hotato b")[0] is None
    for shell in ("hotato run a 2>&1", "hotato run $CALL", "hotato run ~/call.wav", "hotato run < in.wav",
                  "hotato run a > /tmp/x.json", "hotato run a > ../x.json"):
        assert tc.split_redirect(shell)[0] is None, shell


def test_commands_are_judged_against_the_released_cli():
    idx = tc.command_index(MANIFEST)
    assert tc.resolve(["contract", "verify", "contracts"], idx) == ("contract verify", ["contracts"])
    assert tc.resolve(["--version"], idx) == ("", ["--version"])
    assert tc.resolve(["autopsy", "label", "x"], idx) == (None, ["autopsy", "label", "x"])
    assert tc.parse_problems("check", ["--demo", "--format", "json"], idx) == []
    assert tc.parse_problems("check", ["--stack", "vapi"], idx) == ["no flag --stack"]
    assert tc.parse_problems("check", ["--format=yaml"], idx) == ["--format yaml: not one of text, json"]


def test_classify_runs_only_what_needs_nothing_but_the_package(tmp_path):
    w = str(tmp_path)
    assert tc.classify("check", ["--demo"], w) == ("run", None)
    assert tc.classify("monitor run", ["--stack", "vapi"], w)[0] == "skip"
    assert tc.classify("record", [], w) == ("skip", "needs an audio device")
    assert tc.classify("record verify", ["r.json"], w) == ("parse", "needs r.json")
    assert tc.classify("check", ["call.wav"], w) == ("parse", "needs call.wav")
    assert tc.classify("check", ["FILE"], w) == ("parse", "placeholder FILE")
    assert tc.classify("check", ["--out", "report.html"], w) == ("run", None)  # an output, not an input
    (tmp_path / "call.wav").write_bytes(b"")
    assert tc.classify("check", ["call.wav"], w) == ("run", None)  # an earlier step made it
    assert tc.classify("check", ["--agent", "chat:http://127.0.0.1:8080/chat"], w)[0] == "skip"
    assert tc.expected_exits("contract verify") == {0, 1} and tc.expected_exits("metrics") == {0}
    assert tc.expected_exits("prove") == {0, 1, 2}
    assert tc.MISSING_INPUT_RE.search("error: 'contracts' is not a directory")
    assert not tc.MISSING_INPUT_RE.search("error: preset not found")  # a CLI mismatch stays a FAIL
    assert tc.classify("check", ["--target", "a/b", "--format", "JSON"], w) == ("run", None)
    assert tc.classify("prove", ["--contracts", "contracts/"], w) == ("parse", "needs contracts/")
    assert tc.classify("check", ["--out", "/etc/x.html"], w)[0] == "skip"
    assert tc.classify("check", ["--out", "../x.html"], w)[0] == "skip"
    # a stack pull needs the vendor's API key; the bundled demo calls need nothing
    assert tc.classify("scan", ["--from", "vapi"], w)[0] == "skip"
    assert tc.classify("scan", ["--from=retell"], w)[0] == "skip"
    assert tc.classify("scan", ["--from", "vapi", "--demo"], w) == ("run", None)
    # an id the reader brings, written inside a token
    assert tc.classify("pin", ["apx-<id>", "--expect", "yield"], w) == ("parse", "placeholder apx-<id>")
    assert tc.classify("check", ["--demo", "--assistant-id", "asst-<id>"], w) == \
        ("parse", "placeholder asst-<id>")
    env = tc.clean_env("/v/bin", "/h")
    assert env["PATH"].startswith("/v/bin") and env["HOME"] == "/h"
    assert not any("TOKEN" in k for k in env)


@pytest.mark.skipif(os.name == "nt", reason="the stand-in hotato command is a shell script")
def test_a_missing_vendor_key_is_not_a_failure_and_everything_else_still_is(tmp_path):
    says = {"vapi": ("error: --api needs your Vapi key in $VAPI_API_KEY; or pass the exported file instead", 2),
            "coval": ("error: --api needs your Coval key in $COVAL_API_KEY; or pass the exported file instead", 1),
            "roark": ("error: unknown option --api", 2),
            "cekura": ("Traceback (most recent call last)", 2)}
    cases = "\n".join(f"  {v}) echo '{m}' >&2; exit {c};;" for v, (m, c) in says.items())
    fake = tmp_path / "bin" / "hotato"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\ncase $2 in\n{cases}\nesac\n")
    fake.chmod(0o755)
    index = tc.command_index({"subcommands": [{"name": "import", "args": [{"name": "--api"}]}]})
    work = tmp_path / "work"
    work.mkdir()
    fails, lines, counts = tc.check_commands(
        [("https://s/p", f"hotato import {v} --api") for v in says], str(fake.parent), index, str(work))
    assert [ln for ln in lines if ln.startswith("needs a key:")] == [
        "needs a key: /p: `hotato import vapi --api` (ran; needs VAPI_API_KEY, not set here)"]
    assert counts == (0, 0, 0, 1)
    assert len(fails) == 3 and all(any(f"import {v} " in f for f in fails) for v in ("coval", "roark", "cekura"))
    # the same sentence with the key set is a real failure: the CLI did not read it
    assert tc.needs_key(2, says["vapi"][0], {"VAPI_API_KEY": "x"}) is None


def test_links_and_sitemaps():
    text = ('<a href="/docs/">d</a><a href="https://hotato.dev/x?y=1#z">x</a>'
            '<a href="https://github.com/a">gh</a><a href="#top">t</a>'
            '<link rel="stylesheet" href="/assets/hotato.abc.css"><script src="app.js"></script>'
            '<a href="/cdn-cgi/l/email-protection#abc">mail</a>')
    assert tc.internal_links("https://hotato.dev/docs/page", text, "https://hotato.dev") == {
        "https://hotato.dev/docs/", "https://hotato.dev/x", "https://hotato.dev/assets/hotato.abc.css",
        "https://hotato.dev/docs/app.js"}
    docs = {"https://s/sitemap_index.xml": b"<sitemap><loc>https://s/a.xml</loc></sitemap>"
                                           b"<sitemap><loc>https://s/b.xml</loc></sitemap>",
            "https://s/a.xml": b"<url><loc>https://s/</loc></url><url><loc>https://s/p</loc></url>",
            "https://s/b.xml": b"<url><loc>https://s/p</loc></url><url><loc>https://s/q</loc></url>"}
    get = lambda u: (200, docs[u]) if u in docs else (404, b"")  # noqa: E731
    assert tc.sitemap_urls("https://s", get) == ["https://s/", "https://s/p", "https://s/q"]
    assert tc.page_commands('<span class="c-cmd">hotato <b>check</b> --demo &amp;</span>'
                            '<span class="c-cmd">hotato check --demo &amp;</span>') == ["hotato check --demo &"]


def test_crawl_fails_on_a_dead_page_a_dead_link_and_a_stale_version():
    site = "https://s"
    docs = {f"{site}/sitemap_index.xml": (404, b""),
            f"{site}/sitemap.xml": (200, b"<loc>https://s/</loc><loc>https://s/gone</loc>"),
            f"{site}/": (200, b'<a href="/missing">m</a> "softwareVersion": "1.23.0" hotato==1.22.0'),
            f"{site}/gone": (404, b""), f"{site}/VERSION": (200, b"1.24.0\n")}
    crawl = tc.Crawl(site, lambda u: docs.get(u, (404, b"")), workers=2)
    r = tc.check_crawl(crawl, "1.24.0")
    assert r.status == "FAIL"
    assert "https://s/gone answered 404" in r.details
    assert any(d.startswith("https://s/missing (linked from /) answered 404") for d in r.details)
    assert "/: softwareVersion 1.23.0; PyPI's latest is 1.24.0" in r.details
    assert any(d.startswith("note: pins hotato==1.22.0") for d in r.details)


def test_claims_skip_without_site_access_and_summary(monkeypatch, tmp_path):
    monkeypatch.delenv("TRUTH_SITE_REPO_DIR", raising=False)
    monkeypatch.delenv("HOTATO_SITE_TOKEN", raising=False)
    assert tc.check_claims("1.24.0", str(tmp_path)).status == "SKIP"
    out = tmp_path / "summary.md"
    tc.step_summary([tc.Result("crawl", "FAIL", "1 problem", ["a | b"])], str(out))
    text = out.read_text()
    assert "| crawl | FAIL | 1 problem |" in text and "- a | b" in text


def test_a_crashing_check_is_its_own_fail(monkeypatch):
    monkeypatch.setattr(tc, "pypi_latest", lambda: "1.24.0")
    monkeypatch.setattr(tc, "Crawl", lambda: 1 / 0)
    res = tc.run(("crawl",))
    assert [(r.name, r.status) for r in res] == [("crawl", "FAIL")]
    assert "ZeroDivisionError" in res[0].reason


def test_summary_escapes_external_text(tmp_path):
    bad = 'case|file\r\n``` <details> [link](url) @user #123'
    out = tmp_path / 'summary'
    tc.step_summary([tc.Result('install', 'FAIL', bad, [bad])], out)
    body = out.read_text()
    assert body.count(r'case\|file') == 2
    for raw in ('```', '<details>', '](', '@user', '#123'):
        assert raw not in body


_DEMO = 'hotato check --demo'
_REF = 'apx-6b6440627a76'
_CI_PIN = f'hotato pin {_REF} --expect yield \\\n    --id refund-cutoff-001 --out contracts'


def _pages(pages):
    """In-memory sitemap and command spans, one span per printed invocation."""
    site = 'https://s'
    docs = {site + path: ''.join(f'<span class="c-cmd">{cmd}</span>' for cmd in commands)
            for path, commands in pages.items()}
    docs[site + '/sitemap.xml'] = ''.join(f'<loc>{url}</loc>' for url in docs)

    def get(url):
        return (200, docs[url].encode()) if url in docs else (404, b'')

    return tc.Crawl(site, get, workers=1).commands()


@pytest.fixture
def replay(tmp_path, monkeypatch):
    """Stand-in CLI: only a check in this cwd can supply a pin's finding."""
    from pathlib import Path

    index = {'check': {'--demo': []}, 'scan': {'--from': ['vapi']},
             'pin': {'--expect': ['yield'], '--id': [], '--out': []},
             'prove': {'--contracts': []}}
    calls = []

    def run(argv, *, cwd, **kwargs):
        calls.append((cwd, argv[1:]))
        finding = Path(cwd) / 'finding'
        if argv[1:] == ['check', '--demo']:
            finding.write_text(_REF)
        elif argv[1] == 'pin':
            if not finding.exists() or finding.read_text() != argv[2].split('#')[0]:
                return tc.subprocess.CompletedProcess(argv, 2, b'', b'No finding yet? Run: hotato check RECORDING')
            (Path(cwd) / 'contracts').mkdir(exist_ok=True)
        else:
            assert argv[1:] == ['prove', '--contracts', 'contracts/']
        return tc.subprocess.CompletedProcess(argv, 0, b'', b'')

    monkeypatch.setattr(tc.subprocess, 'run', run)

    def check(pages):
        result = tc.check_commands(_pages(pages), 'bin', index, str(tmp_path / 'work'))
        return (*result, calls)

    return check


def test_ci_replays_its_own_setup_even_when_an_earlier_page_ran_it(replay):
    fails, _, counts, calls = replay({'/': ['$ ' + _DEMO], '/docs/ci': [_DEMO, _CI_PIN]})
    assert fails == []
    assert counts == (3, 0, 0, 0)
    assert [args for _, args in calls] == [
        ['check', '--demo'], ['check', '--demo'],
        ['pin', _REF, '--expect', 'yield', '--id', 'refund-cutoff-001', '--out', 'contracts']]
    assert calls[0][0] != calls[1][0] == calls[2][0]


def test_a_later_demo_cannot_rescue_a_pin_printed_first(replay):
    fails, _, counts, calls = replay({'/docs/ci': [_CI_PIN, _DEMO]})
    assert len(fails) == 1 and 'No finding yet?' in fails[0]
    assert counts == (1, 0, 0, 0)
    assert [args[0] for _, args in calls] == ['pin', 'check']


def test_docs_without_demo_has_no_finding_for_a_literal_pin(replay):
    fails, lines, counts, calls = replay({'/docs/': [
        'hotato check ./call.wav', 'hotato scan --from vapi',
        f'hotato pin {_REF}#1', 'hotato prove --contracts contracts/']})
    assert counts == (0, 2, 1, 0)
    assert [args for _, args in calls] == [['pin', _REF + '#1']]
    assert len(fails) == 1 and 'exit 2, documented 0: No finding yet?' in fails[0]
    assert any('needs ./call.wav' in line for line in lines)
    assert any('skipped: /docs/: `hotato scan' in line for line in lines)
    assert any('needs contracts/' in line for line in lines)


def test_docs_with_explicit_demo_checks_pin_and_prove_in_order(replay):
    fails, _, counts, calls = replay({'/docs/': [
        _DEMO, f'hotato pin {_REF}#1', 'hotato prove --contracts contracts/']})
    assert fails == []
    assert counts == (3, 0, 0, 0)
    assert len({cwd for cwd, _ in calls}) == 1
    assert [args[0] for _, args in calls] == ['check', 'pin', 'prove']


def test_repeated_steps_replay_in_place_and_cannot_supply_a_different_page(replay):
    # The old sanitized path was 'docs_ci' for both URLs.
    pin = f'hotato pin {_REF}'
    fails, _, counts, calls = replay({'/docs/ci': [_DEMO, pin, _DEMO], '/docs-ci': [pin]})
    assert len(fails) == 1 and fails[0].startswith('/docs-ci:')
    assert counts == (3, 0, 0, 0)
    assert [args[0] for _, args in calls] == ['check', 'pin', 'check', 'pin']
    assert calls[0][0] == calls[1][0] == calls[2][0] != calls[3][0]


def test_wrong_literal_id_fails_even_after_setup(replay):
    wrong = 'apx-aaaaaaaaaaaa#1'
    fails, _, counts, calls = replay({'/p': [_DEMO, f'hotato pin {wrong}']})
    assert len(fails) == 1 and wrong in fails[0] and 'exit 2, documented 0' in fails[0]
    assert counts == (1, 0, 0, 0) and calls[-1][1] == ['pin', wrong]


@pytest.mark.parametrize('cmd, reason', [
    ('hotato nonexistent', 'is not a command'),
    (f'hotato pin {_REF} --old-expect yield', 'no flag --old-expect'),
])
def test_unknown_command_or_renamed_option_fails_before_launch(replay, cmd, reason):
    fails, _, _, calls = replay({'/p': [_DEMO, cmd]})
    assert len(fails) == 1 and reason in fails[0]
    assert len(calls) == 1


@pytest.mark.parametrize('cmd, code, stderr, reason', [
    (_DEMO, 1, b'Traceback (most recent call last)\nRuntimeError', 'crashed (exit 1)'),
    (_DEMO, 1, b'', 'exit 1, documented 0:'),
    (f'hotato pin {_REF}', 1, b'', 'exit 1, documented 0:'),
    (f'hotato pin {_REF}', 2, f'no stored envelope for {_REF}'.encode(), 'exit 2, documented 0:'),
])
def test_crash_changed_exit_or_missing_literal_id_is_a_failure(tmp_path, monkeypatch, cmd, code, stderr, reason):
    def run(argv, **kwargs):
        return tc.subprocess.CompletedProcess(argv, code, b'', stderr)

    monkeypatch.setattr(tc.subprocess, 'run', run)
    fails, _, counts = tc.check_commands(_pages({'/p': [cmd]}), 'bin',
                                         {'check': {'--demo': []}, 'pin': {}}, str(tmp_path))
    assert len(fails) == 1 and reason in fails[0]
    assert counts == (0, 0, 0, 0)


def test_duplicate_locations_do_not_replay_a_whole_page_twice():
    def get(url):
        return (200, b'<loc>https://s/a</loc><loc>https://s/a</loc>') if url.endswith('/sitemap.xml') else (404, b'')

    assert tc.sitemap_urls('https://s', get) == ['https://s/a']


def test_prove_usage_error_is_not_an_inconclusive_verdict(tmp_path, monkeypatch):
    def run(argv, **kwargs):
        stderr = (b'usage: hotato prove [-h] [--contracts DIR]\n'
                  b'hotato prove: error: argument --contracts: expected one argument')
        if argv[-1] != '--contracts':
            stderr = b'INCONCLUSIVE'
        return tc.subprocess.CompletedProcess(argv, 2, b'', stderr)

    monkeypatch.setattr(tc.subprocess, 'run', run)
    cmds = _pages({'/p': ['hotato prove --contracts', 'hotato prove --contracts contracts']})
    fails, lines, counts = tc.check_commands(cmds, 'bin', {'prove': {'--contracts': []}}, str(tmp_path))
    assert len(fails) == 1 and 'expected one argument' in fails[0]
    assert counts == (1, 0, 0, 0) and 'contracts contracts` exit 2' in lines[0]


def test_inline_output_is_confined_and_does_not_consume_the_next_argument(tmp_path):
    assert tc.classify('check', ['--out=../report.html'], str(tmp_path))[0] == 'skip'
    assert tc.classify('check', ['--out=x.html', 'call.wav'], str(tmp_path)) == ('parse', 'needs call.wav')


@pytest.mark.parametrize('version, describe_rc, printed, reason', [
    ('2.11.30', 0, _DEMO, '--version'),
    ('2.11.3', 1, _DEMO, 'describe'),
    ('2.11.3', 0, 'pip install hotato', 'no hotato commands'),
])
def test_install_cannot_pass_on_partial_or_missing_evidence(tmp_path, monkeypatch, version, describe_rc, printed, reason):
    class Pages:
        error = None

        def commands(self):
            return _pages({'/p': [printed]})

    def run(argv, **kwargs):
        if argv[-1] == '--version':
            return tc.subprocess.CompletedProcess(argv, 0, f'hotato {version}', '')
        if 'describe' in argv:
            return tc.subprocess.CompletedProcess(argv, describe_rc, tc.json.dumps(MANIFEST), '')
        return tc.subprocess.CompletedProcess(argv, 0, b'', b'')

    monkeypatch.setattr(tc.subprocess, 'run', run)
    result, _ = tc.check_install(Pages(), '2.11.3', str(tmp_path))
    assert result.status == 'FAIL' and reason in result.reason
