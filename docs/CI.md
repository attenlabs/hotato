# CI: gate a PR on turn-taking

hotato scores turn-taking timing from call recordings, so a pull request
carries a running score and fails when a pinned moment stops meeting the
policy it was labelled against. The workflow runs offline with zero extra
dependencies.

`hotato pin` saves timing limits in every yield contract (a yield later than
1.5 s, or talk-over longer than 1.5 s, fails), so a very late yield is a
failure, not a pass. Override per pin with `--max-time-to-yield` and
`--max-talk-over`.

Two ways to gate on a pinned contract. The Action runs `hotato prove`, so a
CI run also writes `proof.json`, and its text says which one it was ("tested
your agent" or "(FROZEN CLIP)"):

- **Frozen** (default): `hotato prove --contracts contracts/` re-scores the
  recording each contract was created from. It catches evidence, policy and
  scorer drift, and a pinned bad call stays red whatever you change. It does
  not test the agent, and says so ("(FROZEN CLIP)", also in proof.md;
  proof.json marks the contracts lane `mode: frozen`).
- **Replay**: `hotato prove --contracts contracts/ --replay-agent TARGET`
  replays each contract's caller audio against the agent built from the pull
  request, records the new call and scores it with the same policy. The pull
  request stays red until the call passes, and turns green when the agent is
  fixed. See [Replay the pinned caller](#replay-the-pinned-caller-against-the-pr-build)
  below and [REPLAY.md](REPLAY.md).

## One command writes the record CI renders

`hotato start --demo` runs the whole loop offline and writes a Failure Record
under `hotato-failure-record/` -- `failure-record.{json,md,html,svg}`: one
caught failure with its evidence, in four paste-safe shapes. The Action below
renders it per non-passing unit (its `records` output). The demo prints the
headline, the Markdown and SVG share paths, and the verifier:

```
Conversation failed: Agent did not yield; measured talk-over was 2.5 s.

  Share in a PR:      hotato-failure-record/failure-record.md
  Share as an image:  hotato-failure-record/failure-record.svg
  Verify the record:  uvx --from hotato==1.25.2 hotato record verify hotato-failure-record/failure-record.json
```

Preview it locally, then scaffold the durable gate into your own repository
in one command:

```bash
hotato init starter --stack generic --out .
# stack-tuned instead:  --stack vapi, retell, twilio, livekit, pipecat
```

That writes a CI workflow verifying `contracts/` and re-scoring `fixtures/`
on every push and pull request (a no-op until your first one lands), plus a
stack-tuned `hotato.yaml`, `contracts/`, and `fixtures/`.

## The root Action: run a committed suite from any repository

The repository root ships a composite GitHub Action: a repository with no
hotato source can run a committed suite, conversation test, or contract
verification and gate on hotato's exit status. The default run is offline --
the pinned Action revision executes straight off PYTHONPATH on the standard
library alone, reaching no package index, no model, no ASR, no Node tool, no
external judge, and no secret.

Composite Action since v1.4.0. Adopt the current release (v1.25.2), pinned
by its full commit SHA; resolve the tag to its SHA first:

```bash
git ls-remote https://github.com/attenlabs/hotato refs/tags/v1.25.2
```

Then commit this workflow (replace the `attenlabs/hotato` pin with the SHA
the command printed):

```yaml
name: conversation QA

on:
  pull_request:

permissions:
  contents: read

jobs:
  conversation-qa:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683 # v4.2.2
      - id: hotato
        # Pin by full commit SHA (immutable); the comment names the release.
        uses: attenlabs/hotato@<full-commit-sha>  # v1.25.2
        with:
          suite: tests/voice/qa.suite.json
          agent: support-agent
      # Artifact upload is an explicit consumer step, pinned by full commit
      # SHA; the Action itself never uploads, comments, or notifies.
      - if: always()
        uses: actions/upload-artifact@834a144ee995460fba8ed112a2fc961b36a5ec5a # v4.3.6
        with:
          name: hotato-conversation-qa
          path: ${{ steps.hotato.outputs.output }}
          if-no-files-found: error
```

`permissions: contents: read` is sufficient. By default the Action never
posts a comment, uploads an artifact, or sends a notification -- retention and
publication stay under your workflow's control. To get one pull-request
comment per run (verdict, the cases that did not pass with their evidence,
the comparison with the base branch, and links to Failure Records and
evidence cards), set `comment-pr: true`, grant `pull-requests: write`, and
optionally pass the base branch's result as `baseline`:
[PR-COMMENT.md](PR-COMMENT.md).

### Inputs

Exactly one of `suite`, `test`, `contracts` selects what runs (a
workspace-relative committed path); `agent` names the agent under test.
Everything else is optional:

| Input | Meaning |
|---|---|
| `release` | Defaults to the commit SHA |
| `output` | Defaults to `.hotato/results` |
| `parallel` | Suite worker cap; never changes result bytes |
| `transcript` / `trace` / `state` | Evidence files for a test run |
| `gate-advisory` | Test runs only; passes `--gate-judge` so the model-judged rubric lane gates |
| `render-records` / `record-limit` | Failure Records for non-passing cases (default on, at most 100) |
| `comment-pr` | `true` posts the PR report to one sticky comment and the job summary ([PR-COMMENT.md](PR-COMMENT.md)); default `false` reads no token |
| `replay-agent` | Contracts runs only: `cmd:<command>` or `ws://host:port/path`. Replays each pinned caller against that agent and scores the new call instead of the frozen recording ([REPLAY.md](REPLAY.md)) |
| `baseline` | The base branch's result of the same kind, for the report's comparison |
| `badge` | Workspace-relative path for a README badge JSON, e.g. `.github/badges/hotato.json` ([README badge](#readme-badge)); empty writes nothing |
| `github-token` | The token the comment step uses; defaults to the workflow token |
| `hotato-version` | Which install to use -- see below |

`hotato-version` pins the install to one of three forms:

| Value | Effect |
|---|---|
| `action` (default) | Installs the pinned Action revision itself, `--no-deps`, no package-index egress -- exactly the revision your workflow pinned |
| an exact version, e.g. `1.25.2` | `pip install --no-deps hotato==1.25.2` |
| `preinstalled` | Skips installation (hotato is already on the runner) |

A range or `latest` is refused, so the pin always names one exact
revision. Suite policy lives in the committed suite file -- the Action
never overrides a suite's `inconclusive_policy`.

### Annotations

Every failing contract of a contracts run is also a GitHub error annotation on
`<bundle>/contract.json` (`::error file=...,line=1,title=hotato contract
failed: <id>::the agent did not yield to the caller`), so it shows on the pull
request's Files tab and the checks list, next to the job summary. A tampered,
refused or not-scorable contract is a failing row too. Annotations change
nothing about the exit code.

### Outputs and the exit contract

The step exit IS hotato's exit code, so the job gates without any extra
step:

| Exit | Meaning |
|---|---|
| 0 | every deterministic check passed under the committed policy |
| 1 | a deterministic check or a `success.required` condition failed |
| 2 | the verdict was withheld (refuse policy), or a usage/validation error |

Gating a folder of recordings with `hotato check FOLDER --fail-on critical`
(or `warning`): exit 1 when any incident is at or above that level, and exit 2
when any file could not be analysed (refused or corrupt), with a line naming
it, even if every other file is clean. A folder where nothing was analysed
never passes the gate. Without `--fail-on` the exit stays 0 once the folder
was checked.

The machine JSON stays primary:

| Output | Meaning |
|---|---|
| `output` | Results directory |
| `suite-result` | The machine result JSON path |
| `summary` | The rendered Markdown |
| `records` | Failure Record directory when produced, else empty |
| `pr-report` | The rendered PR report (the sticky comment body), else empty |
| `exit-code` | As a string |
| `status` | `pass`, `fail`, `inconclusive`, or `error`, read from the machine result -- presentation only |
| `hotato-version` | The executed package version |
| `badge` | The badge JSON path when `badge` was set and written, else empty |

The five-lane summary (Outcome, Policy, Conversation, Speech, Reliability)
appends to the job page on pass and on failure, with the reproduce command
and the evaluated check ids. A lane with no evaluated check renders NOT_RUN;
a lane whose checks lack the evidence they require renders INCONCLUSIVE,
never PASS. The model-judged rubric lane reports in its own advisory section
with `gate enabled: true|false`, changes the exit only when
`gate-advisory: true` was set, and reports ERROR when no local judge answers.

The conformance fixture:
[`tests/fixtures/action-consumer/`](../tests/fixtures/action-consumer/);
`.github/workflows/tests.yml` runs the same consumer shape against the
local checkout on every pull request (job `action-smoke`).

## Run the project's test set from hotato Cloud

If your calls are in a hotato Cloud app, the Action can run the moments you pinned there. Pin a
failing call under **Add to test set**, create a project API token in Settings, store it as a
repository secret, then:

```yaml
- uses: attenlabs/hotato@<full commit sha>
  with:
    app-url: https://your-app.example.com
    project: <project id from Settings>
    token: ${{ secrets.HOTATO_TOKEN }}
    max-reply-p95-s: "1.2"          # optional gates; empty uses the app's saved limits
    max-talk-over-per-min: "2"
```

The Action downloads the pinned moments with the token, runs them offline with `hotato contract
verify`, and reports the run back, so it shows under **Tests** in the project.

- A moment that passed when it was pinned is **expected to pass**. When it turns red the build fails.
- A moment that was already failing when it was pinned is a **known failure**. It is listed in the job
  summary and never fails the build; when it passes it reads "fixed".
- The reply time P95 (end of the caller's turn to the agent's next speech, as `hotato check` reports it) and
  the talk-over rate (seconds the agent started speaking over the caller, per minute) are measured over the
  pinned moments' recordings. A recording that cannot be scored (for example two channels that are one
  voice) is listed as not measured, in the job summary and in the run; a gate that measures nothing fails
  rather than passes.
- With `app-url` set, leave `suite`, `test` and `contracts` empty. The token is sent only to `app-url`
  (https, or http for localhost) and is never printed. Offline mode (a bundle committed in the repo)
  reads no token and is unchanged.
- The test set can also run on a schedule (hourly, daily or weekly) from the Test set page; the
  worker queues it.

## README badge

`hotato badge` turns a result hotato already wrote (`hotato contract verify
--format json`, a suite run, or a test run; the Action's `suite-result`) into
a [shields.io endpoint](https://shields.io/badges/endpoint-badge) JSON in your
own repository, and prints the README Markdown for it:

```bash
hotato contract verify contracts/ --format json > contract-verify.json
hotato badge contract-verify.json        # writes .github/badges/hotato.json
```

```markdown
[![voice tested with hotato](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Facme%2Fvoice-agent%2Fmain%2F.github%2Fbadges%2Fhotato.json)](https://hotato.dev/?utm_source=badge)
```

The badge reads `voice tested | hotato 12/12 pass`: green when every check
passed, red otherwise. The raw URL comes from the `origin` remote (GitHub;
the default branch from `origin/HEAD`, else the current branch); any other
host takes `--url`. Nothing is hosted by hotato and the command makes no
network call: shields.io reads the committed file, so the repository must be
public. The same result file always gives the same bytes.

In the Action, set `badge:` and commit the file on the default branch:

```yaml
# .github/workflows/voice-badge.yml
on:
  push:
    branches: [main]
permissions:
  contents: write
jobs:
  hotato:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: attenlabs/hotato@v1.25.2
        with:
          contracts: contracts/
          badge: .github/badges/hotato.json
      - if: always()
        run: |
          git config user.name github-actions
          git config user.email github-actions@users.noreply.github.com
          git add .github/badges/hotato.json
          git diff --cached --quiet || git commit -m "Update hotato badge"
          git push
```

The badge step runs on pass and on failure (a failing run makes a red
badge), is fail-open, and never changes the step's exit code. The README
Markdown is printed in the log and added to the job summary.

## Replay the pinned caller against the PR build

A frozen contract never changes, so it cannot tell you the agent is fixed.
Point the contracts run at the agent built from the pull request instead:

```yaml
      - id: hotato
        uses: attenlabs/hotato@<full-commit-sha>  # v1.25.2
        with:
          contracts: contracts
          replay-agent: "cmd:python agent.py --replay"
```

Or from a shell step:

```bash
hotato prove --contracts contracts/ --replay-agent 'cmd:python agent.py --replay' \
    --contracts-junit contracts-junit.xml
```

A layout that works from day one: contracts for moments the agent already
handles (green on the frozen clip) in `contracts/`, and the known-failing
moments in a folder you verify only with the replay agent. A fixed agent turns
the replay green; an agent that still talks over the caller, yields later than
the saved limit, or never speaks stays red (a silent agent is not scorable,
which fails closed).

For each contract, hotato streams the pinned caller channel into the agent in
20 ms frames, takes one frame of agent audio back per caller frame, writes the
new two-channel call under the output's `replay/` directory, and scores it with
the contract's own onset, label and policy. Exit codes are the same as the
frozen run: 0 every replayed call passed, 1 a replayed call failed or could not
be completed, 2 a usage error. `cmd:` runs a local agent process over
stdin/stdout; `ws://127.0.0.1:PORT/PATH` reaches a `hotato.replay.v1` bridge
into a LiveKit room, a Pipecat pipeline or a SIP leg. An installed hotato
without `--replay` refuses the `replay-agent` input instead of falling back to
the frozen re-score. Protocol, determinism and limits: [REPLAY.md](REPLAY.md).

## Drop it in

Copy [`.github/workflows/hotato.yml`](../.github/workflows/hotato.yml) into
your repository at the same path. That is the whole setup. On the next
pull request it will:

- install the package with `pip install .`
- score the bundled barge-in suite to a JSON envelope
- render a Markdown summary with [`scripts/pr_comment.py`](../scripts/pr_comment.py)
- post or update one sticky comment (found by a hidden marker, so it stays
  a single comment across runs)
- fail the job on any regression

The sticky comment shows a pass/fail line, a per scenario table (expect,
yielded, time to yield, talk over, result), and a short regressions
section.

The job needs `pull-requests: write` to post the comment -- the workflow
already requests it; if your org restricts the default `GITHUB_TOKEN`,
grant that scope.

## Point it at your own recordings

The bundled suite is a self-test: it scores frozen synthetic fixtures,
proving the harness works. The strongest gate for your agent is a suite of
your OWN bad moments, pinned with `hotato fixture create` and run with
`hotato run --scenarios DIR --audio DIR`; full loop:
[BAD-CALL-TO-CI.md](BAD-CALL-TO-CI.md). Or replace one step, `Score
turn-taking (head)`, with your own capture and score:

1. play each corpus `*.caller.wav` into your agent
2. record your agent's reply
3. score the pair, caller on channel 0 and your agent on channel 1:

```bash
hotato run --stereo your_call.wav --expect yield --format json --no-fail > head.json
```

The envelope shape and exit codes are identical, so render, comment, and
gate steps stay exactly as they are. Keep `--no-fail` on the score step so
the comment still posts on a regression -- the true pass/fail lives in the
envelope's `exit_code`, which the `Fail on regression` step reads.

## Deltas against the base branch

When the workflow can install and score the base branch, it runs the same
suite there in an isolated venv as the baseline. Any scenario where
overlap grew (talk-over up) or the agent stopped later (time to yield up)
lists under Regressions with the delta. Best effort: when it can't run,
the comment falls back to the current pass/fail table and the gate still
holds.

## Gate timing drift against a saved baseline

`hotato baseline check` turns those deltas into a hard gate. Commit a
tolerance file naming how much each timing dimension may rise, save a
baseline run envelope, and the check exits 1 the moment a candidate run
drifts beyond a tolerance:

```yaml
# tolerances.yaml -- how much increase each dimension may absorb
response_gap_sec: "+10%"     # percent of the baseline mean
seconds_to_yield: "+0.05"    # absolute seconds
```

```bash
hotato run --suite barge-in --format json --no-fail > baseline.json   # once, on main
hotato run --suite barge-in --format json --no-fail > candidate.json  # per PR
hotato baseline check tolerances.yaml baseline.json candidate.json --junit drift.xml
```

Dimensions: `seconds_to_yield`, `talk_over_sec`, `response_gap_sec`,
`premature_start_sec`; each side's value is the pooled mean across its
scorable events. Every dimension is lower-is-better timing, so the gate is
one-sided: an improvement always passes, and a dimension with no
measurements on a side refuses (exit 2) rather than passing silently.
`--format json` emits the machine envelope with the per-dimension deltas;
`--junit drift.xml` feeds the same CI test widgets as `hotato contract
verify --junit`. Exit codes: 0 within tolerance, 1 drift beyond tolerance,
2 usage error.

## Feed the CI test widget: `--junit`

`hotato suite run --junit suite.xml` and `hotato prove --junit proof.xml`
write the same JUnit XML the contract and baseline gates emit, so one
upload feeds GitLab's `artifacts.reports.junit`, Jenkins `junit`, Azure
`PublishTestResults@2`, or CircleCI `store_test_results`:

```bash
hotato suite run ci.suite.yaml --agent support-v3 --junit suite.xml
hotato prove --contracts contracts/ --gauntlet --junit proof.xml
```

The file mirrors each command's grouping: one `<testsuite>` per dimension
(suite run) or per evidence lane (prove), one `<testcase>` per test or
lane. A scored FAIL is a `<failure>` carrying the measured reason; an
INCONCLUSIVE dimension, a `SIMULATOR_INVALID` run, or a refused lane is an
`<error>` with the refusal reason preserved -- never a `<failure>` and
never a silent pass, so the dashboard shows red exactly when the exit code
gates. The XML carries no timestamp and renders byte-identically on a
repeat run.

## Render a comment yourself

`hotato pr comment RESULT --base BASE` renders the same report the Action
posts, from any suite run, test run, or contract verification result
([PR-COMMENT.md](PR-COMMENT.md)).

For the self-test envelope this workflow scores,
`scripts/pr_comment.py` is stdlib only and reads the same JSON the CLI
emits, so you can preview the comment locally:

```bash
hotato run --suite barge-in --format json | python3 scripts/pr_comment.py
```

Add `--base base.json` to include deltas against a saved baseline run.

## The other ready-made gate: pytest

If your CI already runs pytest, one flag adds the same regression gate:
`pytest --hotato-suite` scores the battery after your tests and fails the
session on a regression. Point it at your own labelled sets with
`--hotato-suite-scenarios` and `--hotato-suite-audio`. Details:
[`PYTEST.md`](PYTEST.md). For richer artifacts on a gate failure, `hotato
report` renders the visual report and `hotato team` tracks the trend
([`REPORTS.md`](REPORTS.md)).

## GitLab CI, Jenkins, Azure Pipelines, CircleCI: `hotato init ci`

The gate is exit-code driven, so it runs in any CI. `hotato init ci`
writes the one canonical config the chosen system reads:

```bash
hotato init ci --system gitlab     # .gitlab-ci.yml
hotato init ci --system jenkins    # Jenkinsfile
hotato init ci --system azure      # azure-pipelines.yml
hotato init ci --system circleci   # .circleci/config.yml
```

Every generated config does the same four things: install the pinned
hotato release (the version that generated the file), verify `contracts/`
with `hotato contract verify`, re-score `fixtures/` with `hotato run`, and
publish the JSON reports plus the JUnit file. A regression exits non-zero
and fails the pipeline; an empty `contracts/` or `fixtures/` directory is
a normal starting state, and each gate is a no-op until your first one
lands.

- **GitLab CI**: one `hotato` job on `python:3.12`;
  `artifacts.reports.junit` feeds the merge request test widget, and the
  JSON reports upload with `when: always`.
- **Jenkins**: a declarative pipeline on a `python:3.12` docker agent
  (swap in `agent any` on a controller with Python 3.10+); `junit` and
  `archiveArtifacts` publish in the `post { always }` block.
- **Azure Pipelines**: `UsePythonVersion@0` plus script steps;
  `PublishTestResults@2` feeds the Tests tab and `PublishBuildArtifacts@1`
  keeps the JSON reports, both on `always()`.
- **CircleCI**: a `cimg/python:3.12` job wired into a workflow;
  `store_test_results` feeds the Tests tab and `store_artifacts` keeps the
  JSON reports.

`--out DIR` writes into another directory (default `.`, the repo root
where each system looks for its config); `--force` overwrites an existing
file. The pinned version is the hotato that generated the file; bump it in
one place when you upgrade.
