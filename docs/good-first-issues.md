# Good first issues

Small tasks, each found by reading the code or the docs and checked against the tree on 10 December 2026. Every one names the file to change and what done looks like. Pick one, say so in an issue or a draft pull request so two people do not collide, and send the change. Setup and the checks to run are in [`CONTRIBUTING.md`](../CONTRIBUTING.md#your-first-contribution-in-five-minutes).

Each task is worth one pull request. Run `python -m pytest -q` and `ruff check src tests` before you open it.

## Docs that disagree with the code

### 1. Retell list-calls: docs say there is no list endpoint, the code lists calls

- **Where:** docs/CONNECT.md (lines 44 and 62), docs/AUTOPSY.md (the `--call-id` row, line 62), llms-full.txt (regenerate, do not hand-edit)
- **What:** `src/hotato/capture.py` lists `retell` in `LIST_STACKS` and `_list_retell` calls `POST /v3/list-calls`. `docs/CONNECT.md` still says "Retell has no list endpoint" and `docs/AUTOPSY.md` says `--call-id` is required for Retell. A user who reads the docs pulls call by call when `hotato scan --from retell --since 7d` works.
- **Done when:** Both docs say `scan --from retell` lists recent calls and `--call-id` is optional, the pull request links the Retell list-calls API reference, `python scripts/build_llms_full.py` has been run, and `python -m pytest -q tests/test_positioning_lockstep.py` passes.

### 2. AUTOPSY.md quick start names five platforms; the code pulls from nine

- **Where:** docs/AUTOPSY.md (the heading at line 27 and the command list under it)
- **What:** The heading reads "Vapi, Retell, Bland, Synthflow, Millis" and the list shows five `hotato scan --from` lines. `LIST_STACKS` in `src/hotato/capture.py` also holds `twilio`, `telnyx`, `elevenlabs` and `cartesia`.
- **Done when:** The heading and the command list cover all nine stacks in `LIST_STACKS`, each line names its credential variable from the table in `docs/CONNECT.md`, and the generated files are rebuilt with `python scripts/build_llms_full.py`.

## Docs

### 3. Document NO_COLOR and FORCE_COLOR

- **Where:** docs/CLI.md (or the generator that writes it, `scripts/build_cli_doc.py`), `src/hotato/intro.py`
- **What:** `_use_color` in `src/hotato/intro.py` turns colour off when `NO_COLOR` is set and on when `FORCE_COLOR` is set, otherwise it follows whether the output is a terminal. No page under `docs/` mentions either variable, so a user piping output into a log cannot learn the switch.
- **Done when:** A short section in the CLI reference names both variables, says which one wins when both are set (read `_use_color`), and says the first-run screen is the surface they apply to; the generated CLI doc check in `make` passes.

## Code and tests

### 4. Add a recording scaffold for one more stack

- **Where:** src/hotato/capture.py (`STACKS` at line 95, `_SETUP` at line 1492), src/hotato/cli.py (the `--stack` choices at line 3088), `tests/test_capture.py`
- **What:** `hotato connect --setup STACK` accepts `vapi`, `twilio`, `livekit`, `pipecat` and `retell`. `hotato scan --from` also pulls from `telnyx`, `elevenlabs`, `bland`, `synthflow`, `millis` and `cartesia`, which have no copy-paste recording scaffold.
- **Done when:** One of them has a template that names the vendor's own documented recording option (link the page in the pull request), `hotato connect --setup <name>` prints it, it is in `STACKS`, and `tests/test_capture.py` has a case beside the existing parametrised setup test.

### 5. Test the first-run screen's colour and width handling

- **Where:** `src/hotato/intro.py`, a new tests/test_intro.py
- **What:** `_use_color` (honours `NO_COLOR`, `FORCE_COLOR` and non-terminal streams) and `render` (the full logo at or above `_LOGO_WIDTH`, a compact header below it) have no test of their own.
- **Done when:** Tests cover `NO_COLOR` set, `FORCE_COLOR` set, a stream without `isatty`, a width of 40 and a width of 120, and that `render(color=False)` contains no escape sequence (`"\033"`); `python -m pytest -q tests/test_intro.py` passes.

### 6. Pin the report palette's readable contrast

- **Where:** `src/hotato/theme.py`, a new tests/test_theme_contrast.py
- **What:** `INK` and `MUTED` are drawn over `GROUND` and `SURFACE` in every report. Nothing checks that an edit to the palette keeps that text readable.
- **Done when:** A stdlib-only test computes the WCAG contrast ratio for each text and background pair, fails below 4.5:1 for `INK` and `MUTED`, and passes on the current palette; name the four ratios in the test's failure message.
