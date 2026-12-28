# Egress: every way hotato can reach the network

hotato reads recordings and writes reports on your machine. This page lists
every code path in the package that can open a network connection, start a
server, or download model weights. Each one is off by default. It runs only
when you name it: a command whose job is to reach a service, a flag, or a
setting you control. A test (`tests/test_egress_doc.py`) scans `src/hotato/`
and fails when a module with a network path is missing from this page, so the
list cannot drift.

How to read the tables:

- **Module** is the file under `src/hotato/`.
- **Turned on by** is the command, flag or setting that starts the path.
- **Default** is what happens when you do not set it.

## Runs entirely on your machine

These open no connection of their own: local `check` (without OTLP export, live config or hosted diarization), local `pin`,
`prove` (without `--replay-agent`), `scan` on a folder, `init`, `dtmf`,
`persona`, `scenario validate`, `suite run`, `mock init`, `mock calls` and
`judge assert`. The core imports only the Python
standard library.

`mock serve` listens on `127.0.0.1` by default. `doctor` can probe a model
server and `judge run` contacts one. The default is local; see the model
opt-ins below.

## Reaches a service because that is the command's job

| Module | Turned on by | Default |
|---|---|---|
| `capture.py` | `scan --from STACK` (Vapi, Retell, Twilio, Telnyx, Bland, Synthflow, Millis, ElevenLabs, Cartesia) with a key from `hotato connect` or `--api-key`. `ingest` and `monitor run --stack` use the same fetcher. | No call is made unless you run the command with a key. `--demo` scores a bundled recording. Redirects drop your credentials, and private hosts are refused unless `HOTATO_ALLOW_PRIVATE_URLS=1`. |
| `daily_pull.py`, `genesys_pull.py`, `ultravox_pull.py`, `kore_pull.py`, `plivo_pull.py`, `vocode_pull.py`, `amazon_connect_pull.py`, `dialogflow_cx_pull.py` | `scan --from` or `monitor run --stack` for that platform. Each reaches the platform's list and download endpoints through the `capture.py` fetcher. | Off. Loaded only when you name the platform. |
| `integrations/elevenlabs.py` | `scan --from elevenlabs` | Off. One GET through `capture.py`. |
| `mcp_tools.py` | The MCP `ui` tool, when an agent asks for the console's state | Loopback only: one connect to `127.0.0.1` on the console's own port to see whether it is up. Nothing leaves the machine. |
| `candidate.py` | A Vapi assistant fetch when you bind a candidate with an assistant id and key | Off. One GET through `capture.py`. |
| `importers/_common.py` | `import VENDOR --api` reads your tests from the vendor's API (Bluejay, Roark, Coval, Vapi, ElevenLabs, Cekura) with the key in its environment variable. | Off. Without `--api` the import reads a file you already hold and makes no call. GETs only, through `capture.py`; the key goes only to the vendor's API host or `--base-url` (https, or http to localhost) and is never printed. |
| `ingest.py` | `hotato ingest --stack S --event PAYLOAD.json` | Off. It is not a server: you call it once per webhook event. It downloads the `recording_url` in an event only over http(s) and only when the host passes the private-host check (no private, loopback or metadata addresses) and, if `HOTATO_INGEST_ALLOWED_HOSTS` is set, is on that list. A LiveKit or Pipecat event reads a local file inside `HOTATO_INGEST_DIR`. |
| `inspectcfg.py` | The `check --fix-plan RESULT --assistant-id ID` or `--agent-id ID` path that reads one Vapi or Retell assistant config (GET only) | Off unless requested. |
| `monitor.py` | `monitor run --stack STACK` pulls new calls through `capture.py`. An alert goes out only when a rule fires and you set that destination. | A rule that names a channel with no destination is refused (exit 2) before the first cycle. |
| `notify.py` | One POST per fired alert to a Slack, Teams, JSON webhook or PagerDuty destination: `--slack-webhook-url`, `--teams-webhook-url`, `--webhook-url`, `--pagerduty-routing-key`, or the matching `HOTATO_*` variable | Off. What leaves is the call id, rule id, score, incident kinds with timing numbers and a report path or link. Audio, credentials and transcript text stay out. A failed delivery never changes the exit code. |
| `monitor.py` (email) | `--email-to` or `HOTATO_ALERT_EMAIL_TO`, with `HOTATO_SMTP_HOST` and `HOTATO_SMTP_FROM` set | Off. Every send upgrades to STARTTLS with a verified certificate before login, and a server without STARTTLS fails the delivery. `monitor test-alert` sends one labelled test per channel only when you run it. |
| `telephony.py` | `load telephony run PLAN.json` with a Twilio, Vapi, Retell or Telnyx provider in the plan | Off. A plan with a real provider must declare its billable limits (calls, cost, allowed destinations). Credentials come from your environment. Fixed HTTPS origins, no redirects, no proxy. The `local` provider opens nothing. |
| `call_runtime.py` | A SIPp target in a load plan | Loopback only. A remote target needs `allow_remote`, an IP allowlist and an acknowledgement in the plan. |
| `websocket_transport.py`, `replay.py`, `replay_stacks.py` | `prove --replay-agent` or `contract verify --replay --agent` with a `ws://` or `wss://` target (LiveKit and Pipecat targets included) | A loopback target needs nothing. A remote target is refused unless you pass `--replay-allow-remote`. |
| `replay_vapi.py`, `replay_hosted.py` | `contract verify --replay --agent vapi:<assistantId>` (also `prove --replay-agent`, `ab`) | Refused unless you pass `--replay-allow-remote`. Places one paid Vapi call per contract and sends the pinned caller audio to `api.vapi.ai` with your `VAPI_API_KEY` or `hotato connect vapi` key. `--replay-max-calls` (default 20) caps the calls. No redirects, no proxy. `HOTATO_VAPI_API_BASE` is accepted for loopback hosts only. |
| `replay_elevenlabs.py`, `replay_hosted.py` | `contract verify --replay --agent elevenlabs:<agentId>` (also `prove --replay-agent`, `ab`) | Refused unless you pass `--replay-allow-remote`. Places one billed ElevenLabs conversation per contract and sends the pinned caller audio to `api.elevenlabs.io` (or the regional host you name in `HOTATO_ELEVENLABS_REGION`) with your `ELEVENLABS_API_KEY` or `hotato connect elevenlabs` key. Built from ElevenLabs' documentation and not run against a live account. `--replay-max-calls` (default 20) caps the calls of a whole run, `vapi:` and `elevenlabs:` together. No redirects, no proxy. `HOTATO_ELEVENLABS_API_BASE` is accepted for loopback hosts only. |
| `livekit_session.py` | A `livekit:` replay target, or `load caller run` against a LiveKit room, with `hotato[livekit]` installed | Loopback unless `--replay-allow-remote` or `--allow-remote` is passed. |
| `caller.py` | `load caller run --ollama-model M` | Loopback only: a non-loopback `--ollama-endpoint` is refused. |
| `chat_sim.py` | `simulate --chat URL` | A host other than `localhost`, `127.0.0.1` or `::1` is refused (exit 2) before any request unless you pass `--egress-opt-in`. Redirects are refused. Only the caller turn text is sent. |
| `redteam/runner.py` | `redteam --chat URL` | Same gate as `chat_sim.py`, lifted by `--egress-opt-in`. `--judge llm` uses the model endpoint below. |
| `cloud/connections.py` | Connecting a platform in the console or team server (`hotato ui`, `hotato cloud serve`): a key check and the agent list | Off until you save a platform key. Fixed vendor hosts only; the URL never comes from input. |
| `cloud/monitoring.py`, `cloud/simcases.py` | Monitor pulls, alert destinations and simulated-call targets set up in the team server | Off until you configure them. `HOTATO_CLOUD_PRIVATE_TARGETS=0` refuses destinations that resolve to a private address (allowed by default on a self-hosted server). |
| `cloud/oidc.py` | Single sign-on, when an identity provider is configured for an organisation | Off. Talks only to the configured provider; redirects are not followed. |
| `cloud/security.py` | The breached-password check when a new password is set (sign-up, invite, password change), `HOTATO_CLOUD_PWNED_CHECK=1` | Off. Sends only the first 5 hex characters of the password's SHA-1, with padding. |
| `cloud/storage.py` | `HOTATO_CLOUD_ARTIFACT_BUCKET`: recordings kept in a Cloud Storage bucket | Off. Without it, recordings stay in the local artifact folder. |
| `cloud_cli.py` | `hotato cloud push --url URL` (or `HOTATO_CLOUD_URL`) | Off. Posts results only to the team server you name. |
| `state_adapter.py` | A library call to `load_state_adapter` with an `http` adapter or a `sql` adapter over a network DSN. No command does this: `suite run` uses the local mock. | The config must set `egress_opt_in: true`, or the load is refused before any connection. |
| `drive.py` | A library call to `place_call_twilio`, `place_call_telnyx` or `place_call_vapi`, which places a real, billable call. No command calls it. | Refused before any request unless `HOTATO_DRIVE_OPT_IN=1` is set, and it needs real credentials. |
| `integrations/otel.py`, `cli.py` | `check WAV --otel`, `HOTATO_OTEL_EXPORT=1`, or `report.to_otel()` | Off. An `OTEL_EXPORTER_OTLP_ENDPOINT` on its own never sends. One trace per call with the file name, incident kinds and timing numbers, never audio or transcript. `check WAV --otel FILE --out report.html` reads a local trace instead. See [`OTEL-EXPORT.md`](OTEL-EXPORT.md). |

## The model endpoint

| Module | Turned on by | Default |
|---|---|---|
| `llm.py` | Every command that asks a model: `generate`, `scenario generate`, `simulate` with a model caller, `judge`, `redteam --judge llm` | `127.0.0.1:11434` (Ollama) or `127.0.0.1:8080` (llama.cpp). Another host is refused unless `HOTATO_LLM_ALLOW_REMOTE=1`, or `allow_remote` in `~/.hotato/llm.json`, or `judge run --judge-egress-opt-in`. No proxy, no redirect to another host. |
| `rubric.py` | `judge run --judge SPEC` | A local Ollama judge. A non-local endpoint, or a hosted provider, is refused (exit 2) unless you pass `--judge-egress-opt-in` or set `HOTATO_JUDGE_EGRESS_OPT_IN=1`. |
| `sim_test.py` | The model that writes scenarios on the team server's scenario page, once `HOTATO_JUDGE_PROVIDER` is set (`ollama`, `openai`, `anthropic` or `gemini`), and `make_llm` in Python. No command calls it. | Local Ollama. A hosted provider or a non-local endpoint raises before any request unless `HOTATO_JUDGE_EGRESS_OPT_IN=1`. |

## Model downloads

hotato never fetches weights on its own. A run whose weights are missing stops
and names the command that fetches them.

| Module | Turned on by | Default |
|---|---|---|
| `setup_doctor.py` | `hotato models pull NAME`: an Ollama model through your local Ollama, `kokoro`, or `whisper:SIZE` through Hugging Face. `require_weights` in this file is the check the modules below call. | Off. `models pull` is the one command that downloads. |
| `transcribe.py` | `run_single(transcribe=True)` (Python) | Loads Whisper only from the local cache or a local folder. An uncached model stops with the `models pull` line. `HOTATO_ALLOW_MODEL_DOWNLOAD=1` allows the download on first use. |
| `simulate_voices.py` | `simulate --audio --tts kokoro` | Same rule and variable. |
| `diarize.py` | The pyannote and Sortformer diarizers (library use) | Same rule and variable. A local checkpoint folder or file in `HOTATO_DIARIZE_MODEL` or `HOTATO_SORTFORMER_MODEL` loads with no check. The hosted `pyannoteai` diarizer uploads audio and is refused without `egress_opt_in`. |

`HF_HUB_OFFLINE=1` keeps the Hugging Face libraries offline even when
`HOTATO_ALLOW_MODEL_DOWNLOAD=1` is set.

## Listens for connections

| Module | Turned on by | Default |
|---|---|---|
| `sim/toolmock.py` | `mock serve SPEC` | Binds `127.0.0.1`. `--host` changes that, and it is your choice. |
| `localui.py` | `hotato ui` | Binds `127.0.0.1`. `--host` changes that and prints a warning; a port check connects to the same address only. |
| `cloud/worker.py` | `hotato cloud serve` and its worker | Binds `127.0.0.1` unless you pass `--host`. The worker uses `socket` only for its host name. |
| `production.py` | The library's `ProductionGateway`. No command starts it. | Refuses any bind that is not loopback. |

## Outside the package

The GitHub Action (`action.yml`, `ci/action/pr_comment_post.py`) posts one
pull request comment with the workflow token only when `comment-pr: true`. It
skips fork pull requests and never changes the gate exit code.

## Related

- [`SECURITY.md`](../SECURITY.md) for the posture and how to report a problem
- [`THREAT-MODEL.md`](THREAT-MODEL.md) for the command-by-command threat model
- [`INGEST.md`](INGEST.md) for how a webhook payload is treated as data
- [`LOCAL-MODELS.md`](LOCAL-MODELS.md) for setting up the local model
