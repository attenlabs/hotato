# Good first issues

Small tasks, each found by reading the code or the docs and checked against the tree on 10 December 2026. Every one names the file to change and what done looks like, and has an open issue labelled `good first issue`. Pick one, comment on its issue so two people do not collide, and send the change. A task leaves this page when its pull request merges; the tasks that merged by 11 December 2026 are gone. Setup and the checks to run are in [`CONTRIBUTING.md`](../CONTRIBUTING.md#your-first-contribution-in-five-minutes).

Each task is worth one pull request. Run `python -m pytest -q` and `ruff check src tests` before you open it.

## Code and tests

### 1. Add a recording scaffold for one more stack

- **Issue:** [#237](https://github.com/attenlabs/hotato/issues/237)
- **Where:** src/hotato/capture.py (`SETUP_STACKS` and `_SETUP`), src/hotato/cli.py (the `--stack` choices of `connect --setup`), `tests/test_capture.py`
- **What:** `hotato connect --setup STACK` accepts `vapi`, `twilio`, `livekit`, `pipecat`, `retell` and `telnyx`. `hotato scan --from` also pulls from `elevenlabs`, `bland`, `synthflow`, `millis` and `cartesia`, which have no copy-paste recording scaffold.
- **Done when:** One of them has a template that names the vendor's own documented recording option (link the page in the pull request), `hotato connect --setup <name>` prints it, it is in `SETUP_STACKS`, and `tests/test_capture.py` has a case beside the existing parametrised setup test.
