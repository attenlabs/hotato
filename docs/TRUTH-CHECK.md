# Truth check

A nightly check that the live product does what hotato.dev says it does. Every other gate
compares a page with something its own repository committed; this one compares the live site
with the released package and the running services. It is read-only and needs no cloud
credentials.

- Script: `scripts/truth_check.py` (stdlib only).
- Schedule: `.github/workflows/truth-check.yml`, daily at 05:17 UTC, and by hand
  (`workflow_dispatch`).
- On a FAIL the run fails, and one open issue labelled `truth-check` is created or commented
  on with the table of results. A run with no FAIL closes that issue with a link to the run.

## The checks

Each prints `PASS`, `FAIL` or `SKIP` with a one-line reason, then its details. The script exits
1 when any check fails.

| check | what it proves | FAIL when |
|---|---|---|
| `install` | `pip install hotato==<latest on PyPI>` in a fresh virtualenv, then every `hotato ...` command the site prints (its command spans, `uvx` forms read as `hotato`) | the install fails, `hotato --version` is not the release, a printed command names a subcommand, flag or choice the released CLI does not have (judged from `hotato describe --format json`), or a command that needs only the package exits outside its documented codes (0, or 1 for verdict commands such as `contract verify`; `prove` also uses 2 for could not tell; elsewhere 2 is a usage error) |
| `claims` | the site repository's own `tools/check_claims.py --online`, with the live `atlas/feed.json` and the source of the release on PyPI (tag `v<latest>`) as the package | the claims check fails |
| `crawl` | every URL in the sitemaps answers 200, every internal link on those pages resolves, `/VERSION` and every page's `softwareVersion` equal PyPI's latest | any of those does not hold; pinned `hotato==X` examples on older versions are listed as notes |

Commands are run in the order a page prints them, in one working directory per page, so a
page's own flow (`hotato check --demo`, then `hotato pin <id>`, then `hotato prove`) is exercised
as a reader would follow it. A command is **parsed only** (checked against the CLI, not run) when
it needs an input the reader brings (`call.wav`, `FILE`, `<id>`, a folder an earlier step did not
make). It is **skipped** when it needs network credentials or a voice stack (`capture`, `pull`,
`monitor`, `serve`, `vapi health`, ...), an audio device, or is a shell pipeline. A command that stops
with exit 2 because a vendor key is not set (`hotato import vapi --api`) is listed as **needs a key**:
the check sets no keys. Every parsed, skipped and needs-a-key command is listed in the output.

## Access

- The site repository is private. The claims check reads it with the optional repository secret
  `HOTATO_SITE_TOKEN` (a fine-grained token with read-only contents access to that repository);
  without it the check reports `SKIP`. Locally, `TRUTH_SITE_REPO_DIR=<clone>` uses a local clone
  (its `TRUTH_SITE_REF`, default `main`). The claims check judges the site repository's `main`,
  which can be ahead of the release that is live.

## Running it

```
python3 scripts/truth_check.py                       # all checks
python3 scripts/truth_check.py --only crawl,claims   # some
python3 scripts/truth_check.py --out truth.json      # also as JSON
```

`TRUTH_SITE_URL` and `TRUTH_PRODUCT_REPO` point it elsewhere.
