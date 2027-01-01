# CI: gate a PR on turn-taking

hotato scores turn-taking timing from call recordings, so a pull request
carries a running score and fails when a pinned moment stops meeting the
policy it was labelled against. The workflow runs offline with zero extra
dependencies.

`hotato pin apx-<id>` saves timing limits in yield contracts (a yield later than
1.5 s, or talk-over longer than 1.5 s, fails), so a very late yield is a
failure, not a pass. Override per pin with `--max-time-to-yield` and
`--max-talk-over`. `pin --stereo` and `pin --promote` save only the limits you
pass; without them any yield passes, however late.

Two ways to gate on a pinned contract. The Action runs `hotato prove`, so a
CI run also writes `proof.json`, and its text says which one it was ("pinned caller replayed
against the agent" or "(FROZEN CLIP)"):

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

## See a finding, then add the gate

`hotato check --demo` checks a bundled call offline. It prints the finding and the
setting to check, and writes the result as JSON. The `local/` subfolder holds
the listening page with audio and a JSON file that tells `pin` where to find
the recording. Don't share that folder. The demo exits 0: it is not a gate.

```bash
hotato check --demo
```

```text
hotato-output/local/listen-apx-6b6440627a76.html
hotato-output/local/autopsy-apx-6b6440627a76.json
hotato-output/autopsy-apx-6b6440627a76.json
```

Then add the gate to your own repository with one command:

```bash
hotato init starter --stack generic --out .
# stack-tuned instead:  --stack vapi, retell, twilio, livekit, pipecat
```

It writes these files, and refuses to overwrite one that is there unless you pass `--force`:

| File | What it is |
|---|---|
| `.github/workflows/hotato-contracts.yml` | on every push and pull request and once a week: `hotato prove --contracts contracts`. Passes while `contracts/` is empty. |
| `hotato.yaml` | the folders and the stack you chose |
| `HOTATO.md` | the next steps |
| `contracts/` | where `hotato pin` puts the moments CI checks |
| `reports/` | where you can keep reports |
| `.gitignore` | keeps recordings and local output out of git |

For a vendor whose calls hotato can download (Vapi, Retell, Twilio) the workflow also
has a weekly scan, switched off until you turn it on.

## The root Action: verify your pinned contracts from any repository

The repository root ships a composite GitHub Action: a repository with no
hotato source can verify its committed contracts and gate on hotato's exit
status. The default run is offline -- the pinned Action revision executes
straight off PYTHONPATH on the standard library alone, reaching no package
index, no model, no ASR, no Node tool, no external judge, and no secret.

**A contract contains call audio** (`audio/event.wav`). Commit it only if everyone
who can read the repository may hear that call. Keep customer calls in a private
repository.

Composite Action since v1.4.0. Adopt the current release (v2.12.1), pinned
by its full commit SHA; resolve the tag to its SHA first:

```bash
git ls-remote https://github.com/attenlabs/hotato refs/tags/v2.12.1
```

Then commit this workflow (replace the `attenlabs/hotato` pin with the SHA
the command printed):

```yaml
name: voice contracts

on:
  pull_request:

permissions:
  contents: read

jobs:
  hotato:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683 # v4.2.2
      - id: hotato
        # Pin by full commit SHA (immutable); the comment names the release.
        uses: attenlabs/hotato@<full-commit-sha>  # v2.12.1
        with:
          contracts: contracts
      # Artifact upload is an explicit consumer step, pinned by full commit
      # SHA; the Action itself never uploads, comments, or notifies.
      - if: always()
        uses: actions/upload-artifact@834a144ee995460fba8ed112a2fc961b36a5ec5a # v4.3.6
        with:
          name: hotato-contracts
          path: ${{ steps.hotato.outputs.output }}
          if-no-files-found: error
```

`permissions: contents: read` is sufficient. By default the Action never
posts a comment, uploads an artifact, or sends a notification -- retention and
publication stay under your workflow's control. To get one pull-request
comment per run (verdict, the contracts that did not pass with their
evidence, an ASCII barge-in timeline of the caught moment, and the comparison
with the base branch), set `comment-pr: true`,
grant `pull-requests: write`, and optionally pass the base branch's result as
`baseline`.

### Inputs

`contracts` (a workspace-relative directory of committed contract bundles)
selects what runs. Everything else is optional:

| Input | Meaning |
|---|---|
| `release` | Defaults to the commit SHA |
| `output` | Defaults to `.hotato/results` |
| `transcript` | Transcript JSON used as assertion context for the run |
| `render-records` / `record-limit` | Failure Records for non-passing contracts (default on, at most 100) |
| `comment-pr` | `true` posts the PR report to one sticky comment and the job summary; default `false` reads no token |
| `replay-agent` | `cmd:<command>` or `ws://host:port/path`. Replays each pinned caller against that agent and scores the new call instead of the frozen recording ([REPLAY.md](REPLAY.md)) |
| `baseline` | The base branch's `contract-verify.json`, for the report's comparison |
| `badge` | Workspace-relative path for a README badge JSON, e.g. `.github/badges/hotato.json` ([README badge](#readme-badge)); empty writes nothing |
| `github-token` | The token the comment step uses; defaults to the workflow token |
| `python-version` | Python for `actions/setup-python` (default 3.12) |
| `hotato-version` | Which install to use -- see below |

`hotato-version` pins the install to one of three forms:

| Value | Effect |
|---|---|
| `action` (default) | Runs the pinned Action checkout directly (no pip step, no package-index egress) -- exactly the revision your workflow pinned |
| an exact version, e.g. `2.12.1` | `pip install --no-deps hotato==2.12.1` |
| `preinstalled` | Skips installation (hotato is already on the runner) |

A range or `latest` is refused, so the pin always names one exact
revision.

### Annotations

Every failing contract is also a GitHub error annotation on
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
| 0 | every contract passed |
| 1 | a contract failed |
| 2 | the verdict was withheld (inconclusive or refused), or a usage/validation error |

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
| `suite-result` | The machine result JSON path (`contract-verify.json`) |
| `summary` | The rendered Markdown |
| `records` | Failure Record directory when produced, else empty |
| `pr-report` | The rendered PR report (the sticky comment body), else empty |
| `exit-code` | As a string |
| `status` | `pass`, `fail`, `inconclusive`, or `error`, read from the machine result -- presentation only |
| `hotato-version` | The executed package version |
| `badge` | The badge JSON path when `badge` was set and written, else empty |

The conformance fixture:
[`tests/fixtures/action-consumer/`](../tests/fixtures/action-consumer/);
`.github/workflows/tests.yml` runs the same consumer shape against the
local checkout on every pull request (job `action-smoke`).

## README badge

`hotato prove --badge` turns a result hotato already wrote (`hotato contract verify
--format json`, or the Action's `suite-result`) into
a [shields.io endpoint](https://shields.io/badges/endpoint-badge) JSON in your
own repository, and prints the README Markdown for it:

```bash
hotato contract verify contracts/ --format json > contract-verify.json
hotato prove --badge contract-verify.json        # writes .github/badges/hotato.json
```

```markdown
[![hotato contracts](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Facme%2Fvoice-agent%2Fmain%2F.github%2Fbadges%2Fhotato.json)](https://hotato.dev/?utm_source=badge)
```

The badge says whether the agent was run. After a replay (--replay-agent) it
reads "voice tested: hotato 12/12 pass", green when every check passed, red
otherwise. After a stored clip was only re-scored it reads "stored clip: hotato
12/12 re-scored", grey when it passes (never green, because the agent was not
run) and red when it fails. With no contracts it reads "hotato: no contracts".
The raw URL comes from the `origin` remote (GitHub;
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
      - uses: attenlabs/hotato@v2.12.1
        with:
          contracts: contracts/
          badge: .github/badges/hotato.json
      - if: always()
        run: |
          git config user.name github-actions
          git config user.email github-actions@users.noreply.github.com
          git add .github/badges/hotato.json
          git diff --cached --quiet || git commit -m "Update hotato prove --badge "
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
        uses: attenlabs/hotato@<full-commit-sha>  # v2.12.1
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
new two-channel call to `hotato-replay/` (the Action: `replay/` in its output
directory; `--replay-out DIR` changes it), and scores it with
the contract's own onset, label and policy. Exit codes are the same as the
frozen run: 0 every replayed call passed, 1 a replayed call failed or could not
be completed, 2 a usage error. `cmd:` runs a local agent process over
stdin/stdout; `ws://127.0.0.1:PORT/PATH` reaches a `hotato.replay.v1` bridge
into a LiveKit room, a Pipecat pipeline or a SIP leg. An installed hotato
without `--replay` refuses the `replay-agent` input instead of falling back to
the frozen re-score. Protocol, determinism and limits: [REPLAY.md](REPLAY.md).

## Drop it in

No contracts yet? Copy [`ci/github_action.yml`](../ci/github_action.yml)
into your repository as `.github/workflows/hotato.yml`. It installs the
released hotato from PyPI and needs nothing else from this repository:

```yaml
name: hotato

on:
  push:
  pull_request:

permissions:
  contents: read

jobs:
  turn-taking:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0
        with:
          python-version: "3.12"
      - name: Install hotato
        run: python -m pip install "hotato==2.12.1"
      - name: Check one recorded call
        run: hotato check calls/barge-in.wav --onset 2.0 --expect yield --format json > hotato-check.json
      - name: Re-score the pinned calls
        if: always() && hashFiles('contracts/**/contract.json') != ''
        run: hotato prove --contracts contracts/ --out hotato-proof --contracts-junit contracts-junit.xml
      - if: always()
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: hotato
          path: |
            hotato-check.json
            contracts-junit.xml
            hotato-proof/
          if-no-files-found: ignore
```

On every push and pull request it:

- checks one recorded call, caller on channel 0 and your agent on channel 1,
  and exits 1 when the agent did not yield in time
- once `contracts/` holds a pinned call, re-scores every contract with
  `hotato prove --contracts` and writes a JUnit report
- uploads the JSON result, the JUnit report and the proof, pass or fail

Replace `calls/barge-in.wav` and `--onset 2.0` with your own recording and
the second the caller starts talking; add one check step per recording. For
a pull-request comment, a base-branch comparison or a replay against the PR
build, use [the root Action](#the-root-action-verify-your-pinned-contracts-from-any-repository)
instead.

hotato's own `.github/workflows/hotato.yml` is not a template: it installs
hotato from its own source tree and scores the bundled self-test suite, so
it only runs inside the hotato repository.

## Point it at your own recordings

The strongest gate for your agent is a suite of your OWN bad moments,
pinned with `hotato pin` and run with `hotato prove --contracts contracts/`;
full loop: [BAD-CALL-TO-CI.md](BAD-CALL-TO-CI.md). To score a fresh call on
every run instead:

1. play the caller audio into your agent
2. record your agent's reply
3. score the pair, caller on channel 0 and your agent on channel 1:

```bash
hotato check your_call.wav --onset 2.4 --expect yield --format json > hotato-check.json
```

Replace `2.4` with the second the caller starts. Exit 0 is a pass, 1 means the
agent missed the expectation, 2 means the call was not scorable or the
command was wrong. **Prefer that process status, without `--no-fail`.**

If you use `--no-fail` to save a completed score first, still fail the job
on command errors or missing/invalid output. The JSON `exit_code` is the
frozen 2.7 bit, not the process status. It may be 0 even if nothing was
judged, or 1 for a former failure that now passes or is reported as unjudged.
Read `process_exit_code` instead: 0 is a pass, 1 a fail, 2 not judged, with
`--no-fail` too. Files saved by 2.11.1 or older do not have it; for those,
reject either a measured fault or incomplete coverage (including an empty set):

```python
ok = env["summary"]["failed"] == 0 and env["summary"]["events"] > 0 and not env["summary"].get("not_scorable", 0)
```

Fail the job if `ok` is false.

## Deltas against the base branch

The root Action compares a run with the base branch: pass the base branch's
`contract-verify.json` as `baseline` and the PR report lists which contracts
went red or green. To fail the job when timing drifts, use the tolerance gate
below.

## Gate timing drift against a saved baseline

`hotato prove --tolerances` turns those deltas into a hard gate. Commit a
tolerance file naming how much each timing dimension may rise, save a
baseline run envelope, and the check exits 1 the moment a candidate run
drifts beyond a tolerance:

```yaml
# tolerances.yaml -- how much increase each dimension may absorb
response_gap_sec: "+10%"     # percent of the baseline mean
seconds_to_yield: "+0.05"    # absolute seconds
```

```bash
hotato check baseline.wav --onset 3.0 --expect yield --format json > baseline.json || true   # once, on main
hotato check candidate.wav --onset 3.0 --expect yield --format json > candidate.json || true  # per PR
hotato prove --tolerances tolerances.yaml --before baseline.json --after candidate.json --junit drift.xml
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

`hotato prove --suite SUITE.yaml --agent ID --junit suite.xml` and
`hotato prove --contracts contracts/ --junit proof.xml` write the same JUnit XML the contract and baseline gates emit, so one
upload feeds GitLab's `artifacts.reports.junit`, Jenkins `junit`, Azure
`PublishTestResults@2`, or CircleCI `store_test_results`:

```bash
hotato prove --suite ci.suite.yaml --agent support-v3 --junit suite.xml
hotato prove --contracts contracts/ --gauntlet --junit proof.xml
```

Each evidence lane is one `<testsuite>` with one `<testcase>`: the whole suite is
one lane, the contracts are another, `--gauntlet` a third. A lane that fails is a
`<failure>` carrying its measured counts; a refused or inconclusive lane is an
`<error>` with the refusal reason preserved -- never a `<failure>` and
never a silent pass, so the dashboard shows red exactly when the exit code
gates. The XML carries no timestamp and renders byte-identically on a
repeat run.

## Render a comment yourself

In a clone of the hotato repository, `scripts/pr_comment.py` (stdlib only,
used by hotato's own self-test workflow) reads the JSON `hotato check`
emits, so you can preview a comment locally:

```bash
hotato check call.wav --onset 3.0 --expect yield --format json | python3 scripts/pr_comment.py
```

Add `--base base.json` to include deltas against a saved baseline run.

## The other ready-made gate: pytest

If your CI already runs pytest, one flag adds the same regression gate:
`pytest --hotato-suite` scores the battery after your tests and fails the
session on a regression. Point it at your own labelled sets with
`--hotato-suite-scenarios` and `--hotato-suite-audio`. Details:
[`PYTEST.md`](PYTEST.md). For richer artifacts on a gate failure,
`hotato check WAV --out report.html` renders the visual report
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

Every generated config does the same three things: install the pinned
hotato version (the one that generated the file), verify `contracts/`
with `hotato prove --contracts contracts`, and publish its JSON result
(`contracts-verify.json`) and the JUnit file (`hotato.xml`). A regression exits
non-zero and fails the pipeline. An empty `contracts/` directory is a normal
starting state: the gate does nothing until your first contract lands.

- **GitLab CI**: one `hotato` job on `python:3.12`;
  `artifacts.reports.junit` feeds the merge request test widget, and the
  JSON result uploads with `when: always`.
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
