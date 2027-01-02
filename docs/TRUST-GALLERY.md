# Trust gallery: eight recordings, eight verdicts

Eight named input conditions, each with the `hotato` output it produces.
Every block below is verbatim CLI output from hotato 2.12.1, offline. The rows
correspond to the [trust matrix](TRUST-MATRIX.md).

The clean and echo cases use the bundled examples
`01-hard-interruption.example.wav` and `07-echo-bleed.example.wav` (shipped in
`src/hotato/data/audio/`); the backchannel case uses `02-backchannel-mhm.example.wav`
and `fd-02-backchannel-yielded.example.wav` (in `examples/funnel-demo/audio/`).
The four defect cases (silent caller, silent agent, swap, mono) are
deterministic synthetic fixtures pinned in `tests/test_trust.py`,
each isolating one input defect, so every verdict reproduces byte-for-byte
from the shipped builders.

---

## 1. Safe stereo: the good case

Clean two-channel export, caller on ch0, agent on ch1. `trust` clears it.

```text
$ hotato check 01-hard-interruption.example.wav --trust-only
hotato check --trust-only: 01-hard-interruption.example.wav
  recording: 6.0s, 16000 Hz, 2 channels
  caller (ch0): 2.46s speech, first at 2.39s, peak -1.4 dBFS
  agent  (ch1): 2.71s speech, first at 0.19s, peak -2.6 dBFS
  leading silence: 0.19s
  crosstalk: coherence 0.325 (low) at 0.45s lag
  scorability: separated tracks yes, caller activity yes, agent activity yes
  => eligible for scan
```

**Verdict:** `eligible for scan`, exit 0. Score it -- the only condition
where a full turn-taking verdict is trustworthy without a caveat.

---

## 2. Silent caller: nothing to measure against

The caller channel carries no speech (a dead leg, a wrong export, a muted line).

```text
$ hotato check silent-caller.wav --trust-only
hotato check --trust-only: silent-caller.wav
  recording: 6.0s, 16000 Hz, 2 channels
  caller (ch0): 0.00s speech, -, peak -120.0 dBFS
  agent  (ch1): 5.76s speech, first at 0.19s, peak -9.1 dBFS
  leading silence: 0.19s
  crosstalk: coherence 0.0 (low) at 0.0s lag
  scorability: separated tracks yes, caller activity no, agent activity yes
  => NOT SCORABLE: caller channel has no detected speech
     next step: verify channel mapping or export dual-channel again
```

**Verdict:** `NOT SCORABLE`, exit 2. A yield is a response to a caller --
with no caller, there is nothing to be late to. Hotato names the gap instead
of printing a hollow pass.

---

## 3. Silent agent: no floor to interrupt

The agent channel is empty. There is no floor for the caller to barge into.

```text
$ hotato check silent-agent.wav --trust-only
hotato check --trust-only: silent-agent.wav
  recording: 6.0s, 16000 Hz, 2 channels
  caller (ch0): 2.16s speech, first at 0.99s, peak -9.1 dBFS
  agent  (ch1): 0.00s speech, -, peak -120.0 dBFS
  leading silence: 0.99s
  crosstalk: coherence 0.0 (low) at 0.0s lag
  possible channel swap: channel 0 (mapped as caller) holds the floor 2.16s vs 0.0s on channel 1 (mapped as agent); an agent usually holds the floor longer, so the caller/agent channels may be reversed
  scorability: separated tracks yes, caller activity yes, agent activity no
  => NOT SCORABLE: agent channel has no detected speech
     next step: verify channel mapping or export dual-channel again
```

**Verdict:** `NOT SCORABLE`, exit 2. Hotato also flags a possible channel
swap here: a caller-only recording looks like a mis-mapped agent. Two
independent checks point at the same fix -- re-check the export.

---

## 4. Swapped channels: candidate-eligible, verdict pending confirmation

Both channels carry speech, but the long floor-holder is on the channel
mapped as the caller. `trust` keeps the input candidate-eligible and holds
the verdict until the mapping is confirmed.

```text
$ hotato check swapped-warn.wav --trust-only
hotato check --trust-only: swapped-warn.wav
  recording: 6.0s, 16000 Hz, 2 channels
  caller (ch0): 5.76s speech, first at 0.19s, peak -9.1 dBFS
  agent  (ch1): 0.66s speech, first at 1.99s, peak -9.1 dBFS
  leading silence: 0.19s
  crosstalk: coherence 0.31 (low) at 0.5s lag
  possible channel swap: channel 0 (mapped as caller) holds the floor 5.76s vs 0.66s on channel 1 (mapped as agent); an agent usually holds the floor longer, so the caller/agent channels may be reversed
  scorability: separated tracks yes, caller activity yes, agent activity yes
  => scan with caution: channel 0 (mapped as caller) holds the floor 5.76s vs 0.66s on channel 1 (mapped as agent); an agent usually holds the floor longer, so the caller/agent channels may be reversed
  [!] not verdict-eligible (scan mode): channel mapping unconfirmed: suspected swap/crosstalk; confirm mapping or supply provider metadata
```

**Verdict:** `scan with caution`, exit 0: candidate-eligible, verdict
eligibility waiting on your confirmation. A swap would invert every yield
into a hold, so Hotato surfaces candidates for review and holds the
turn-taking verdict until the mapping is confirmed. Set
`--caller-channel` / `--agent-channel`, or supply provider metadata, to
restore verdict eligibility.

---

## 5. Crosstalk / echo bleed: candidate-eligible, no verdict until each voice has its own channel

The caller channel carries a delayed copy of the agent's own audio. Coherence
pegs at 1.0 and the measured leakage is -9.1 dB.

```text
$ hotato check 07-echo-bleed.example.wav --trust-only
hotato check --trust-only: 07-echo-bleed.example.wav
  recording: 6.0s, 16000 Hz, 2 channels
  caller (ch0): 5.68s speech, first at 0.32s, peak -10.1 dBFS
  agent  (ch1): 5.80s speech, first at 0.20s, peak -1.0 dBFS
  leading silence: 0.20s
  crosstalk: coherence 1.0 (HIGH) at 0.12s lag
  leakage: -9.1 dB (agent->caller, HIGH)
  scorability: separated tracks yes, caller activity yes, agent activity yes
  => scan with caution: cross-channel leakage: agent audio on the caller channel sits at -9.1 dB, a consistent delayed copy (lag 0.12s); leaked audio at this level can be counted as the other party's activity, so a downstream timing measurement may be wrong even though the tracks are separated
  [!] not verdict-eligible (scan mode): channel mapping unconfirmed: suspected swap/crosstalk; confirm mapping or supply provider metadata
```

**Verdict:** `scan with caution`, exit 0: candidate-eligible, with the
turn-taking verdict held back. The "caller" activity may be leaked TTS, so
Hotato still surfaces candidates for review (example 8's scan names the
specific moment). Confirming the channels does not lift this one: export each
voice on its own channel.

---

## 6. Mono: refused by default, tiered under `--diarize`

A single channel. The caller and the agent are mixed into one track.

```text
$ hotato check mono-mixed.wav --trust-only
hotato check --trust-only: mono-mixed.wav
  recording: 6.0s, 16000 Hz, 1 channel
  scorability: separated tracks no, caller activity no, agent activity no
  => NOT SCORABLE: the recording has a single channel, so the caller and the agent cannot be told apart
     next step: export a dual-channel recording with the caller on one channel and the agent on the other
```

**Verdict:** `NOT SCORABLE`, exit 2 -- the gold-standard refusal. Two
alternatives exist: `scan --from` with `--allow-mono` (implied on some stacks)
accepts a mono-only stack in degraded mode (talk-over
unattributable, no SLA gate), and the `--diarize` separation front-end
reports a `high` / `low` / `refuse` tier, stamping the verdict
`indicative_only` at `low`. Neither stands
in for dual-channel. See [TRUST-MATRIX.md](TRUST-MATRIX.md) and
[DIARIZE.md](DIARIZE.md).

---

## 7. Backchannel: not listed, and a stop for one word is a note

A scan of a call where the caller says "mhm" three times over an agent that
keeps talking. A backchannel the agent talks through is not a problem, so
`scan` lists no moment and names the three sounds in a note.

```text
$ hotato scan --stereo 02-backchannel-mhm.example.wav --top 5
hotato scan: 02-backchannel-mhm.example.wav  (6.0s, 0 candidate moments)
Candidates are timing events. No pinnable barge-in or talk-over was found.
  note: 3 short overlaps (0.34 s, 0.35 s, 0.38 s) not counted: each could be an "mm-hm" or a "stop"; listen at 2.10 s, 3.20 s, 4.30 s
  no candidate moments found (no overlap onsets, no response gaps over 2.0s)
```

The same scan on a call where the agent stopped for a one-word backchannel
shows that stop as a note, and lists the silence it left:

```text
$ hotato scan --stereo fd-02-backchannel-yielded.example.wav --top 5
hotato scan: fd-02-backchannel-yielded.example.wav  (8.0s, 1 candidate moment)
Candidates are timing events. No pinnable barge-in or talk-over was found.
  note: the agent stopped for one short word, not counted: right if it was a "stop", wrong if it was a "yes" or an "mm-hm"; listen at 2.00 s
  [ 1] t=2.15s  long_response_gap            gap=5.81s  no agent onset before the end of the recording
        not pinnable: dead air (silence timing)
```

**Verdict:** zero candidates on the first call, one on the second, exit 0
both times. The second note is the stop for "mhm": a "stop" would have measured
the same, so whether the agent was right to stop is **your** call. `scan` reports
the timing; you label `hold` or `yield` (`hotato pin --stereo
fd-02-backchannel-yielded.example.wav --onset 2.00 --expect hold --id one-word
--out contracts`) -- the
intent behind a caller sound is always yours to decide.

---

## 8. Noisy false positive: a candidate that is really the agent

A scan of the echo-bleed call. One candidate is an overlap fact; the
second is Hotato flagging that the "caller" activity is leaked TTS.

```text
$ hotato scan --stereo 07-echo-bleed.example.wav --top 5
hotato scan: 07-echo-bleed.example.wav  (6.0s, 2 candidate moments)
Advisory timing only; the channel verdict was refused.
  WARNING: not fully judged: crosstalk: the agent's voice is also on the caller's channel, 9 dB lower. The caller is heard only when clearly louder than that, so an interruption can be missed. Export each voice on its own channel
  [ 1] t=0.32s  Did not stop when interrupted (barge-in) overlap=3.00s  agent did not go silent within 3.0s
        not pinnable: echo suspected (possibly leaked audio; listen to this moment)
  [ 2] t=0.32s  echo_correlated_activity     WARNING possible agent echo: coherence=1.00 at lag 0.12s  (caller channel looks like leaked TTS; a yield here may be the agent hearing itself)
        not pinnable: echo suspected (possibly leaked audio; listen to this moment)
```

**Verdict:** two candidates, exit 0. Candidate 1 looks like a bad
talk-over. Candidate 2 is Hotato telling you the overlap is probably the
agent hearing its own audio, not the caller interrupting. This is candidate
discovery's failure mode: the net is wide, and Hotato labels a
likely-spurious candidate instead of hiding it. Neither moment can become a
test: `hotato pin` refuses it, exit 2, until the echo is out of the recording.

---

## How to read the gallery

The eight cases fall into three buckets:

- **Score it** (1): clean stereo, verdict-eligible, full confidence.
- **Candidate-eligible, verdict held back** (4, 5): swap and crosstalk keep
  `scan` surfacing candidates (exit 0). For a suspected swap the verdict waits
  for you to confirm the channel mapping; for crosstalk it waits for an export
  with each voice on its own channel. Example 8 is that same echo call under
  `scan`, naming the specific leaked moment.
- **Refuse** (2, 3, 6): silent caller, silent agent, and mono are not
  scorable; Hotato names the reason and the next step, and exits 2.

Case 7 is the everyday case: a candidate with no defect, waiting for your
label. The goal: any Hotato verdict you act on has already survived this
gauntlet.
