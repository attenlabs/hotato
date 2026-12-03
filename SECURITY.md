# Security Policy

This page covers what Hotato sends where, how to report a vulnerability, what
we do with a report and which versions get fixes. It applies to two things
that share one codebase:

- **The open-source package**: the `hotato` CLI, the Python API, the MCP
  server, the pytest plugin, the GitHub Action and the container images built
  from this repository (`ghcr.io/attenlabs/hotato`), including the team console
  you run yourself (`hotato cloud serve`, `Dockerfile.cloud`).
- **The hosted team console**, where Attention Labs offers it: the same console
  code, operated by us. What it stores and its API are in
  [`docs/CLOUD.md`](docs/CLOUD.md) and [`docs/CLOUD-API.md`](docs/CLOUD-API.md).

## Posture: the open-source package

The package sends **no telemetry**. `pip install hotato` pulls zero runtime
dependencies, so the core is standard-library Python with nothing to phone home.

Your call recordings stay on your machine. Scoring, scanning, input-health
checks, reports, fixtures, comparison, verification, diagnosis, plans, patches,
and demos are **offline**: they read the local files you point them at and write
local files, and open no sockets.

Network access happens only when you explicitly run a command whose job is to
reach out, and only against a stack, repository, or webhook you configured:

- `connect` stores a stack's credentials locally at `0600` (no audio moves).
- `pull`, `capture`, and `sweep` fetch recordings from a stack **you** connected.
- `inspect` reads (never writes) a stack's turn-taking config.
- `ingest` runs a webhook worker you host; it treats payloads as data, never as
  instructions.
- `issue` and `pr` act on GitHub through your existing local `gh` auth.
- `cloud push` posts test runs and monitor events to the team console URL you
  pass, with that console's project token.
- `apply` operates on a fresh staging clone only, dry-run by default; it never
  mutates the source or a production stack.

**Hotato never mutates production by default, never uploads your recordings
off-box by default, and never uses a webhook payload as instructions.** The single
off-box audio path is the hosted `--diarizer pyannoteai` backend, which requires
an explicit `--egress-opt-in` flag; the default diarizer is local.

**Proxy env vars are honored; TLS is never disabled.** Hotato's HTTP calls
follow the standard `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` convention, like
`curl`/`pip`/`git`, so it works behind a corporate proxy by default. Every
credentialed endpoint is hardcoded `https://` and certificate validation is
never turned off, so a proxy cannot read or alter a credentialed request
without also controlling a trusted CA. Set `HOTATO_NO_PROXY=1` (or unset the
proxy variables) if you do not trust the ambient proxy environment for a
given run. Full reasoning: [`docs/THREAT-MODEL.md`](docs/THREAT-MODEL.md#network-trust-proxies-and-tls).

Full detail, command by command: [`docs/THREAT-MODEL.md`](docs/THREAT-MODEL.md). A
per-command network table derived directly from the code (which commands are
fully local, which reach your configured vendor and when, which optional
extras add a hosted call): [`docs/EGRESS.md`](docs/EGRESS.md).
For a security review, [`docs/SECURITY-PACKET.md`](docs/SECURITY-PACKET.md)
collects the licence, data flow, build provenance, SBOM and threat model on
one page.

## Audio handling

Every command that touches a real recording (`run`, `capture`, `fixture
create`, `contract create`, `report`, `doctor`, `verify`, `fix trial`) reads
and writes the actual audio bytes, not just metadata about them. Raw call
audio routinely carries:

- names, account numbers, and other identifiers spoken aloud;
- health, financial, or other regulated information a caller states out loud;
- answers to authentication questions (a security question, a card number, a
  one-time code read back);
- the caller's and the agent's voices themselves, which some jurisdictions
  treat as biometric data;
- whatever a recording-consent law in your jurisdiction required notice or
  consent for before the call was captured. That obligation attaches to the
  raw audio you already have; Hotato does not add it and does not remove it.

**Redaction hides metadata, not spoken content.** `contract create`'s default
redaction (leaving off `--include-identifiers`) hides a candidate ref and a
source recording's basename from `contract.json`, `source/call_metadata.json`,
and `evidence/card.svg`. It never touches `audio/event.wav`. Nothing Hotato
ships transcribes, redacts, or bleeps the audio itself: every word either
party said is still audible in the bundle exactly as recorded.

**Do not commit a production contract bundle, or a report built with
`--embed-audio`, to a public repository.** `hotato doctor` on a real
recording sets `--embed-audio` by default; see `docs/REPORTS.md` for the same
caution scoped to reports. Use sanitized fixtures (synthetic or
consent-cleared) for anything public, and keep a real-customer bundle or
embedded-audio report in a private repository or controlled artifact storage.

**A self-contained bundle or report is technically portable, not approved
for distribution.** `contract pack` producing one `.hotato` archive, or
`--embed-audio` producing one `.html` file, makes something easy to attach to
an email, a chat message, or a public issue, and that portability is a
packaging property, not a review of what is inside it. Give it the same
distribution judgment you would give the raw recording, because the raw
recording is inside it.

**When you need to share proof without sharing the recording, prefer an
audio-free evidence summary**: the contract id, the measured timing values,
the trust (input-health) result, the human label, the evidence hashes
(`source.source_audio_sha256` in `contract.json`, or a run envelope's
`audio_provenance` sha256), the contract schema revision that produced it,
and the pass/fail outcome. `hotato contract inspect --format json` and
`hotato contract verify --format json` already carry every one of those
fields without the audio; reach for the bundle or an embedded-audio report
only once that is not enough.

## Reporting a vulnerability

Report privately. Do not open a public GitHub issue, discussion or pull request for:

- a vulnerability in Hotato, its packaging, its images or the hosted console;
- anything involving call recordings, consent, PII, PHI or private audio.

Two private routes:

- **GitHub**: the "Report a vulnerability" button on this repository's
  [Security tab](https://github.com/attenlabs/hotato/security), where shown.
- **Email**: contact@attentionlabs.ai, subject starting `SECURITY:`.

Include what you found, how to reproduce it, the impact you see, and your
version (`hotato --version`, or the image digest). Please do not send real
call recordings or personal data; a synthetic reproduction is enough.

## What happens after you report

| Step | Target |
|---|---|
| Acknowledgement | within 3 business days |
| First assessment (accepted or not, severity) | within 10 business days |
| Fix for a critical or high severity issue | within 30 days of the assessment |
| Fix for a medium or low severity issue | in a following release, within 90 days |
| Public disclosure | coordinated with you, by default when the fix ships and at most 90 days after your report |

We keep you updated until the fix ships, credit you in the advisory and the
CHANGELOG unless you ask us not to, and publish a GitHub Security Advisory
(with a CVE where one applies) for every accepted vulnerability in a released
version. If a fix needs longer, we tell you why and agree a new date with you.
Incidents in the hosted console follow
[`docs/INCIDENT-RESPONSE.md`](docs/INCIDENT-RESPONSE.md).

## Safe harbour

We will not take legal action against, or ask a provider to act against, anyone
who researches and reports in good faith under this policy. Good faith means:

- you test against your own installation, your own account or the bundled
  demo data, never another person's account or data;
- you stop and report as soon as you reach data that is not yours, and do not
  keep, share or use it;
- you avoid degrading the service for others (no volumetric denial of service,
  no spam, no automated scanning that floods the hosted console);
- you give us reasonable time to fix the issue before you disclose it.

If a third party brings a claim over research that followed this policy, we will
say publicly that you acted with our authorisation.

## Scope

In scope:

- the `hotato` package from PyPI and this repository, at a supported version;
- the container images `ghcr.io/attenlabs/hotato` (workspace and `-cloud`);
- the team console, self-hosted or hosted by us when offered, including its
  `/api/v1` machine API, sign-in, SSO and tenant isolation;
- the release and build pipeline in this repository (workflows, signing,
  provenance).

Out of scope:

- the voice platforms, model providers and other services you connect Hotato
  to (report those to their vendor);
- findings that need a compromised machine, a malicious local administrator or
  physical access;
- volumetric denial of service, social engineering and spam;
- automated scanner output without a demonstrated impact.

## Supported versions

| Version | Security fixes |
|---|---|
| 1.25.x (latest minor) | Yes |
| older than 1.25 | No: upgrade to the latest release |
| Hosted console | Always the current deployment; fixes are deployed by us |

Fixes ship as a new patch release of the latest minor version. Confirm an issue
reproduces on the latest release before reporting. How releases are built,
signed and verified: [`docs/SUPPLY-CHAIN.md`](docs/SUPPLY-CHAIN.md); how versions
and deprecations work: [`docs/VERSIONING.md`](docs/VERSIONING.md).
