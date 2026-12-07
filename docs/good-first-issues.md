# Good first issues

Ten small tasks, each found by reading the code or the docs. Every one names the
file to change and what done looks like. Pick one, say so in an issue or a
draft pull request so two people do not collide, and send the change. Setup and
the checks to run are in [`CONTRIBUTING.md`](../CONTRIBUTING.md#your-first-contribution-in-five-minutes).

Each task is worth one pull request. Run `python -m pytest -q` and
`ruff check src tests` before you open it.

## Docs and examples

### 1. Add the missing pages to the docs index

- **Where:** `docs/README.md`
- **What:** `CLOUD.md`, `MONITOR.md` and `PR-COMMENT.md` exist in `docs/` and are
  not listed in the index.
- **Done when:** each page has a one-line entry under the section where it fits,
  and every `docs/*.md` file appears in `docs/README.md`.

### 2. List every example folder in the examples README

- **Where:** `examples/README.md`
- **What:** the Layout block names `scenarios/`, `audio/`, `funnel-demo/` and
  `full-duplex/`. The folders `autopsy`, `bad-call-to-ci`, `counterexample`,
  `custom-metrics`, `interrupted-tool-call`, `livekit-pytest`, `otel-export`,
  `pipecat-eval`, `reference-agent`, `retell`, `set-and-forget`, `twilio`,
  `vapi` and `verify-policy` are not listed.
- **Done when:** each folder has a one-line description in the Layout block,
  taken from that folder's own README or first docstring.

### 3. Give four example folders a README

- **Where:** `examples/livekit-pytest/`, `examples/autopsy/`,
  `examples/funnel-demo/`, `examples/full-duplex/`
- **What:** none has a `README.md`. `examples/vapi/README.md` is the template: a
  "Try it offline" block of three commands, then the live-account commands.
- **Done when:** each folder has a README whose offline commands run from an
  empty directory, and `tests/test_examples_stacks.py` covers the new ones.

### 4. Cover Twilio and Retell in the adapters README

- **Where:** `adapters/README.md`
- **What:** the README does not mention `twilio_capture.py` or
  `retell_capture.py`, though both sit next to the files it describes.
- **Done when:** each adapter has a short entry with its credential environment
  variables (`TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `RETELL_API_KEY`) and one
  example command.

### 5. Document the TypeScript SDK

- **Where:** `docs/SDK.md`
- **What:** the page covers `hotato.sdk` for Python only. `@hotato/sdk` in
  `sdk/typescript/` is not mentioned in `docs/`.
- **Done when:** a section shows `npm install @hotato/sdk`, one `runSuite` call
  and one `verifyContracts` call, and links `sdk/typescript/README.md`.

## Docs that disagree with the code

### 6. Reconcile what the docs say about listing Retell calls

- **Where:** `docs/CONNECT.md` (around line 65), `docs/AUTOPSY.md` (the
  `--call-id` row), `AGENTS.md` ("Other ways in")
- **What:** these say Retell has no verified list endpoint, while
  `src/hotato/capture.py` lists `retell` in `LIST_STACKS` and implements
  `_list_retell` against `POST /v3/list-calls`.
- **Done when:** the three files and the matching lines in `llms-full.txt` agree
  with the code, and the edit is checked with a Retell API reference link in the
  pull request.

### 7. Match the supported-Python statement to the CI matrix

- **Where:** `CONTRIBUTING.md` (the "Supported Python versions" paragraph),
  `.github/workflows/tests.yml`
- **What:** the paragraph says 3.9 to 3.13 is the tested matrix in CI, while the
  `pytest` job in `tests.yml` runs 3.10, 3.11 and 3.12.
- **Done when:** the workflow matrix and the sentence list the same versions, and
  `tests/test_python_support_policy.py` still passes.

## Code and tests

### 8. Add a recording scaffold for one more stack

- **Where:** `src/hotato/capture.py` (the `_SETUP` mapping near
  `_RETELL_SETUP_TEMPLATE`), `tests/test_capture.py`
- **What:** `hotato connect --setup` accepts vapi, twilio, livekit, pipecat and
  retell, while `hotato scan --from` also accepts bland, elevenlabs, synthflow,
  millis and cartesia. Those five have no copy-paste recording scaffold.
- **Done when:** one of them has a template that names the vendor's own
  documented recording option, `hotato connect --setup <name>` prints it, the
  `--stack` choices include it, and a test checks the output.

### 9. Test the first-run screen's colour and width handling

- **Where:** `src/hotato/intro.py`, a new `tests/test_intro.py`
- **What:** `_use_color` (honours `NO_COLOR` and non-terminal streams) and
  `render` (full logo at or above `_LOGO_WIDTH`, compact header below it) have no
  test.
- **Done when:** tests cover `NO_COLOR` set, a stream without `isatty`, a narrow
  width, a wide width, and that `render(color=False)` contains no escape codes.

### 10. Pin the report palette's readable contrast

- **Where:** `src/hotato/theme.py`, a new `tests/test_theme_contrast.py`
- **What:** `INK` and `MUTED` are drawn over `GROUND` and `SURFACE` in every
  report, and nothing checks that an edit to the palette keeps that text
  readable.
- **Done when:** a stdlib test computes the WCAG contrast ratio for each text and
  background pair and fails below 4.5:1 for `INK` and `MUTED`; the current
  palette passes.
