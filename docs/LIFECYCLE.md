# The hotato lifecycle

Turn production failures into portable tests, run candidate releases against
them, and carry evidence with every release. That is the whole product; this
page maps every command onto it.

The loop has five steps you drive, and one that feeds itself:

```text
OBSERVE -> CATCH -> PIN -> TEST -> PROVE
   ^                                  |
   +---------- production ----------- +
```

Eight nouns carry the loop: a **stack** (the platform your agent runs on), a
**recording** (one two-channel call), a **trace** (the call's pipeline events,
from your OTel spans), a **candidate** (a moment hotato flagged for judgment),
a **label** (your one-word verdict on it), a **contract** (the labeled moment,
packaged as a byte-reproducible check), a **suite** (a named set of tests run
together), and a **proof** (every evidence lane composed into one fail-closed
release verdict).

## 1. Observe

Your calls and traces, on your machine. Nothing leaves it.

| What | Command |
| :-- | :-- |
| Store a stack credential once | `hotato connect --stack vapi` |
| Pull recent recordings in bulk | `hotato scan --from vapi --since 7d` |
| Fetch and score one call | `hotato scan --from vapi --call-id ID` |
| Ingest an OTel export as a voice trace | `hotato trace ingest --otel spans.json` |
| Score a webhook's completed call | `hotato monitor run --webhook --stack vapi --event call.json` |

Cost lines render with `hotato check --cost-config`, and the local viewer
(`hotato ui`) shows what the monitor wrote.

## 2. Catch

Deterministic scoring finds what text evals miss: talk-over, dead air, slow
yields, a tool the agent claimed it ran. Five dimensions (outcome, policy,
conversation, speech, reliability), never one blended score, and every number
reproduces byte for byte.

| What | Command |
| :-- | :-- |
| One recording, zero config, the incident list | `hotato check call.wav` |
| One recording, ranked candidate moments | `hotato check call.wav --rank` |
| Every recent call on a stack, one sweep | `hotato scan --from vapi --since 7d` |
| A folder of recordings, ranked dashboard | `hotato analyze recordings/` |
| Is this recording scorable at all | `hotato check call.wav --trust-only` |
| Why a failing event failed, by layer | `hotato check --explain result.json` |
| Cluster failures across many runs | `hotato check --diagnose --fleet runs/` |

A transcript works when there is no audio (`hotato check --rank --transcript
t.json`). The scorer measures timing and say-do, not intent; a mono or
mixed export is refused as NOT SCORABLE, never guessed at.

## 3. Pin

You make the one human decision the loop needs: is this candidate a failure the
agent must never repeat? Your label turns it into a contract: clipped audio,
frame evidence, the policy it was judged under, and a content address, packaged
portable. It re-verifies on any machine, with or without hotato's help.

| What | Command |
| :-- | :-- |
| Label a candidate, mint the contract | `hotato pin STATE#1 --expect yield` |
| Pin a moment from a sweep | `hotato pin --promote SWEEP.json#2 --expect hold` |
| Build a contract directly from a moment | `hotato contract create call.wav --onset 2.0 --expect yield` |

## 4. Test

Run candidates against everything you have pinned, plus conversation tests and
the bundled stress suite. Scoring is deterministic: the same inputs give the
same bytes on every run.

| What | Command |
| :-- | :-- |
| Pinned moments re-checked | `hotato prove --contracts contracts/` |
| A conversation test, per-dimension | `hotato test run TEST.yaml --agent ID` |
| The bundled turn-taking stress suite | `hotato prove --gauntlet` |
| A suite of conversation tests, per-dimension | `hotato prove --suite suite.json` |
| Before/after across a whole battery | `hotato prove --before old/ --after new/` |

## 5. Prove

One command composes every evidence lane you have into one fail-closed,
content-addressed proof: contracts re-verified, suites re-run, before/after
movement measured, the stress suite cleared. The proof headlines its claim
scope, exactly what the evidence establishes: contracts alone re-measure stored
evidence (Captured Evidence), a suite or the stress suite establishes a Test
Suite ran, and a before/after run reaches Candidate Revision only when you bind
the candidate identity (`--candidate-config-hash`, `--provider`). CI gates on
the exit code, and the receipt stays verifiable anywhere.

```bash
hotato prove --contracts contracts/ --before before/ --after after/ --out .hotato/proofs/v42/
```

`pass` means every lane passed. Any failure fails the proof; a lane that could
not support its claim is `inconclusive`, and CI never reads "could not tell" as
green.

The Candidate Revision binding is measured, not asserted. `hotato prove --candidate 
hash --provider vapi --assistant <id>` fetches the candidate's configuration,
canonicalizes it (dropping volatile fields like timestamps and ids), and prints
its content hash. Re-run `hotato prove --candidate verify --provider vapi --assistant
<id> --expect <hash>` after the before/after calls: it refuses (exit 1) if the
configuration drifted mid-run, so a Candidate Revision proof cannot survive a
swapped candidate. The end to end flow:

```bash
hotato prove --candidate hash --provider vapi --assistant asst_123    # -> sha256:...
# record the after calls with your own tooling
hotato prove --candidate verify --provider vapi --assistant asst_123 --expect sha256:...  # exit 1 = drifted, void
hotato prove --before before/ --after after/ --candidate-config-hash sha256:... --provider vapi
```

## ...and production feeds the next loop

The deploy is not the end of the loop; it is the next input. `hotato monitor`
watches completed calls and raises alerts, `hotato ui` shows them, and a bad
call from production lands back in step 2.

| What | Command |
| :-- | :-- |
| Score each completed call as it arrives | `hotato monitor run --webhook --stack vapi --event call.json` |
| Look at calls, alerts and trends | `hotato ui` |
| Trend across runs | `hotato scan CALLS/ --against PREVIOUS` |
| Compare two releases | `hotato prove --release BASELINE CANDIDATE` |

## Where the other commands sit

`hotato check --demo`, `check --demo --all`, and `init --auto` are onboarding: they walk
the loop on bundled calls before you spend a minute of your own. `hotato bench`
and `hotato prove --gauntlet --badge` prove the scorer itself. `hotato describe` emits
the machine-readable manifest a coding agent drives the loop with, and the MCP
server (`hotato-mcp`) exposes the same loop over stdio.
