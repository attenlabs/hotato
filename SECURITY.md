# Security policy

## Reporting a vulnerability

**Report privately**, including concerns about consent, recordings, personal
information (PII) or protected health information (PHI). Do not open a public
issue, discussion or pull request.

- Use **Report a vulnerability** on the [Security tab](https://github.com/attenlabs/hotato/security) if available.
- Or email [contact@hotato.dev](mailto:contact@hotato.dev) with a subject starting `SECURITY:`.

Include `hotato --version`, the impact and steps to reproduce with synthetic data.
Do not send real recordings, credentials or personal data, even privately.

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
Incidents in what we publish follow
[`docs/INCIDENT-RESPONSE.md`](docs/INCIDENT-RESPONSE.md).

## Safe harbour

We will not take legal action against, or ask a provider to act against, anyone
who researches and reports in good faith under this policy. Good faith means:

- you test against your own installation, your own account or the bundled
  demo data, never another person's account or data;
- you stop and report as soon as you reach data that is not yours, and do not
  keep, share or use it;
- you avoid degrading the service for others (no volumetric denial of service,
  no spam, no automated scanning that floods a shared service);
- you give us reasonable time to fix the issue before you disclose it.

If a third party brings a claim over research that followed this policy, we will
say publicly that you acted with our authorisation.

## Scope

In scope:

- the supported `hotato` package from PyPI and this repo, including the CLI,
  Python API, MCP server, pytest plugin and GitHub Action;
- the local console (`hotato ui`) and the self-hosted team server
  (`hotato cloud serve`), including its `/api/v1` machine API, sign-in, SSO
  and tenant isolation;
- the release and build pipeline in this repository (workflows, signing,
  provenance).

Out of scope:

- the voice platforms, model providers and other services you connect hotato
  to (report those to their vendor);
- findings that need a compromised machine, a malicious local administrator or
  physical access;
- volumetric denial of service, social engineering and spam;
- automated scanner output without a demonstrated impact.

## Supported versions

Only the latest minor version gets security fixes, as new patch releases.
Upgrade older versions and confirm the issue on the latest release before reporting.
[Version policy](docs/VERSIONING.md) · [Build, signing and verification](docs/SUPPLY-CHAIN.md)

## Audio handling

**Treat a pinned contract or HTML report like the original recording.**
`check`, `scan`, `pin` and `prove` can work with actual audio, not just metadata.
A portable `.hotato` archive or standalone HTML file isn't cleared for distribution.

- `hotato pin` hides the candidate reference and source basename in `contract.json`,
  `source/call_metadata.json` and `evidence/card.svg`. It does **not** bleep or
  redact speech in `audio/event.wav`. Packing the bundle doesn't remove it.
- `hotato check call.wav` writes a local listening view with audio clips to
  `hotato-output/local/`; it is not for sharing. To send a call to engineering:
  `hotato check call.wav --handoff` (no audio; it still holds a recording
  fingerprint and any call id, `--no-call-id` drops the call id).
  Send only that pair. Do not zip `hotato-output/`: `local/` contains private
  recording paths and may contain audio. Other runs may have left audio there too.
  `--include-audio` writes a file named `contains-audio`. [Report contents](docs/REPORTS.md)
- Keep production bundles and reports in a private repo or access-controlled
  artifact store. Use synthetic or consent-cleared, sanitized fixtures in public.

Voices may count as biometric data. Spoken names, account details, financial and
health information, security answers and one-time codes can all survive in a clip.
Recording notice and consent obligations still apply.

**Share a summary first.** Review `hotato pin --inspect PATH --format json` or
`hotato contract verify --format json` locally. Share only the necessary fields:
contract ID, timing, input health, human label, evidence hashes, schema revision
and verdict. Check identifiers before posting. [Contract contents](docs/CONTRACTS.md)

## Posture: the open-source package

The core uses the Python standard library, with no required third-party packages
and no telemetry. Local scoring, folder scans, input checks, reports, demos and
frozen verification run offline by default. hotato doesn't upload recordings
or change production settings by default.

### What can leave the machine?

| When you enable | Data flow |
|---|---|
| Platform access | `connect` stores credentials locally with mode `0600`. `scan --from` and `monitor run --stack` download recordings from your platform. |
| Webhook ingestion | `ingest` treats one event as data. Recording URLs must use HTTP(S); private, loopback and metadata addresses are refused. `HOTATO_INGEST_ALLOWED_HOSTS` restricts hosts further. |
| Remote replay | `--replay-allow-remote` permits remote targets to receive caller audio. Hosted calls can incur charges. |
| Hosted diarization | The library-only pyannoteai backend uploads audio with `egress_opt_in=True`. The default is local. |
| Team storage | `cloud push` sends results to the specified server. `HOTATO_CLOUD_ARTIFACT_BUCKET` stores recordings in the configured bucket. |
| Exports and alerts | `check --otel` or `HOTATO_OTEL_EXPORT=1` exports incident kinds and timing, not audio. `contract verify --notify` posts a summary. Monitor alerts go to configured Slack, Teams, webhook, PagerDuty or email destinations. |
| Simulations and load | Remote `simulate --chat` and `redteam --chat` need `--egress-opt-in`. Remote caller load targets require explicit permission. Check costs before placing calls. |
| Models | Model endpoints default to local. Remote models require opt-in, for example `--judge-egress-opt-in` or `HOTATO_LLM_ALLOW_REMOTE=1`. Check model download settings separately. |

`hotato ui`, `hotato cloud serve` and `hotato mock serve` listen on `127.0.0.1`
by default. Review access before changing `--host`.

The standard HTTP opener respects `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY`.
HTTPS requests validate certificates. Some transports bypass proxies.
To ignore ambient proxy settings, use `HOTATO_NO_PROXY=1` or unset the variables.
[Proxy and TLS details](docs/THREAT-MODEL.md#network-trust-proxies-and-tls)

[Network paths by command](docs/EGRESS.md) · [Threat model](docs/THREAT-MODEL.md) · [Security review packet and SBOM](docs/SECURITY-PACKET.md)
