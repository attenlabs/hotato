<!--
Thanks for contributing to hotato. We review for correctness first, and hold the
line on the claims checklist below. A change that's technically fine but slips in
an accuracy claim gets sent back regardless. Keep the diff small and focused.
-->

## What

<!-- One sentence: what does this change? -->

## Why

<!-- One sentence: the problem it solves, or the issue it closes (Closes #123). -->

## How tested

<!-- The command you ran and what it printed. -->

## Type of change

- [ ] Bug fix (a number was wrong / a crash / wrong behavior)
- [ ] New synthetic scenario or example fixture
- [ ] New recorded / role-played corpus recording (see the corpus section below)
- [ ] Scorer tuning, a new measured signal, or a new deterministic check
- [ ] Docs
- [ ] Tooling / CI / community scaffolding

## Claims checklist (non-negotiable, these bind code and copy)

- [ ] **No accuracy percentage, no blended score.** No `accuracy %`, no invented
 benchmark result, no leaderboard, no `overall_score`. Validity is millisecond
 measurement error, per-dimension counts, and a confusion matrix
 ([`docs/BENCHMARK.md`](https://github.com/attenlabs/hotato/blob/main/docs/BENCHMARK.md)).
- [ ] **No fabricated numbers.** Every number is a reproducible measurement from a
 recorded or clearly-labeled-synthetic input, or a documented threshold.
- [ ] **Energy is not intent.** No speaker-identity, emotion, or intent claim, in
 code, comments, tests, or docs. Transcription and diarization stay opt-in context
 layers that never feed the reference score.
- [ ] **Two lanes stay separate.** Deterministic checks stay apart from the
 model-judged rubric; a rubric verdict stays advisory.
- [ ] **Synthetic stays labeled.** No synthetic clip is presented as a recorded
 call. `source_type` matches the audio.
- [ ] **The vendored `_engine` is untouched.** Scoring stays byte-identical to
 upstream; `python scripts/sync_engine.py --check` still passes (the drift gate stays green).
- [ ] **The engagement-control pointer stays vendor-neutral.** The output names the
 kind of fix, never a product or vendor, with no internals and no numbers.
 Audio-only is its weaker modality and a local offline model is a known gap.
- [ ] **MIT, forever.** The open core is not relicensed.

## Checks

- [ ] `make ready` passes locally (lint, generated files, the full suite, a clean
 wheel install), or at least `python -m pytest -q` and `python scripts/copy_lint.py`.
- [ ] The title is conventional: `type: summary` (`feat`, `fix`, `docs`, `test`, ...).
- [ ] If I added a fixture, I added or extended a test that loads it through the
 public scorer and asserts its `expected` bounds.
- [ ] If I touched measurement, the benchmark harness still produces sane ms
 errors: `python3 -m hotato.benchmark`.

## Corpus contributions only (delete if not applicable)

- [ ] Audio is **dual-channel** (caller and agent on separate channels).
- [ ] `source_type` is set to match the audio (`real-call` / `role-played`).
- [ ] Consent is on file for **every** audible party (see
 [`docs/CORPUS-GOVERNANCE.md`](https://github.com/attenlabs/hotato/blob/main/docs/CORPUS-GOVERNANCE.md)); the reusable release
 paragraph was used.
- [ ] PII is stripped per the policy; **no PHI**; redaction preserved timing.
- [ ] The label passes `python3 corpus/validate.py <label.json> <audio.wav>`.
- [ ] The `attestation` block is complete and affirmed.

## Anything reviewers should know

<!-- Trade-offs, follow-ups, things you're unsure about. -->
