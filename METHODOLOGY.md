# Methodology

How every number this tool reports is computed, why it is reproducible, and
where the method stops being trustworthy. There is no accuracy percentage in
this document and none is implied anywhere in the tool. What follows describes a
measurement, not a claim about any detector's internal quality.

Hotato scores the audio *timing* of turn-taking from a call recording: whether
the agent stopped talking once the caller started (a yield), how many seconds
that took, how many seconds it kept talking while the caller was talking
(talk-over), and, on the same two tracks, the endpointing timing: how the
agent's response sits around the moment the caller finished speaking. It
measures energy over time. It does not understand speech.

## Read this first: the honest ceiling

The limits come first because they bound everything below.

- **Energy is not intent.** The detector marks a frame "active" when its
 short-time energy crosses a threshold. A cough, a slammed door, or a burst of
 line noise reads as active exactly like a word does. Nothing here recovers
 *meaning*, it recovers *when there was speech-level energy*.
- **You supply the label.** Hotato does not infer intent. You label the
 expected behavior for the event: yield means the agent should stop for the
 caller. hold means the agent should keep speaking through a
 backchannel/noise/acknowledgement. Hotato then measures whether the timing
 matched that label. "mhm" and "stop" can carry identical speech energy; the
 verdict is only ever your label checked against measured timing.
- **Sub-second single-channel boundaries sit near the resolution limit.** At the
 default 10 ms hop a boundary is located to within a frame or two. Boundary
 signals are measured on a track whose runs end at their last frame of measured
 energy, so the hangover that keeps an utterance whole no longer smears the
 trailing edge; on one mixed channel, deciding *whose* energy crossed the
 threshold is still not always possible.
- **Two channels is the gold reference; mono is scorable, quality-gated.** The
 reference input is separated caller and agent tracks: one two-channel WAV or
 two aligned mono WAVs, where each channel is one party and overlap is a fact of
 the recording (both tracks active at once, by construction). A single mixed
 mono call is scorable via the opt-in `[diarize]` front-end (`--mono
 call.wav --diarize`): a diarizer separates the mix into caller/agent activity,
 which is reconstructed and scored through the same path. It is quality-gated --
 above the confidence bar the verdict is labeled `diarized-mono`; below it, the
 verdict is labeled indicative only and no SLA gate fires; a non-separable file
 is refused. Diarized mono never equals a true dual-channel recording for
 sub-second talk-over attribution, and the gate is what keeps that honest per
 file.
- **Out of scope, permanently:** no speaker identification (a diarizer assigns
 anonymous SPEAKER_00/01; it never says who a person is), no speech-to-text, no
 emotion or intent detection, and no claim about any vendor's internal accuracy.
 Word-level semantics are not measured; only the timing of the yield is.

These same limits are emitted inline in the `limits` block of every JSON result
(`core.py`) and in the MCP tool description, so a consuming agent sees them.

## The pipeline, step by step

Everything runs offline, standard-library only (NumPy only accelerates the
per-frame RMS when importable; results are identical without it). Scoring is
deterministic: the same audio and `ScoreConfig` give the same output.

### Default parameters

Every value below is read directly from `ScoreConfig` (`score.py`) and
`VADParams` (`vad.py`); the same defaults apply to both channels unless overridden.

Framing and VAD (`VADParams`, applied per channel):

| Parameter | Default | Meaning |
|--------------------|-----------|---------|
| `frame_ms` | 20.0 ms | analysis window length for one RMS frame |
| `hop_ms` | 10.0 ms | step between frames (the time resolution) |
| `noise_percentile` | 0.10 | quietest 10% of frames estimates the noise floor |
| `rel_db` | 15.0 dB | a frame is active this many dB above the floor |
| `abs_gate_db` | -60.0 dBFS| nothing below this absolute level is ever active |
| `dyn_margin_db` | 22.0 dB | on a rarely-silent channel, hold the threshold at least this far below the loudest frames |
| `hangover_sec` | 0.15 s | stay "active" this long after energy drops |

Signal windows (`ScoreConfig`):

| Parameter | Default | Meaning |
|---------------------------|---------|---------|
| `yield_hangover_sec` | 0.20 s | agent must stay quiet this long to count as yielded |
| `max_search_sec` | 3.0 s | how long after onset a yield is searched for |
| `caller_proximity_sec` | 0.5 s | a yield only counts if the caller held the floor within this window of it |
| `turn_end_silence_sec` | 0.20 s | caller must stay quiet this long for the turn to count as ended |
| `premature_tolerance_sec` | 0.05 s | agent may lead the caller's turn end by up to this before it counts as premature |
| `onset_min_run_sec` | 0.05 s | minimum sustained active run for the caller onset to count |
| `agent_onset_lookback_sec`| 0.10 s | window before onset checked for whether the agent was already talking |

Both onset-detection windows are exposed on `ScoreConfig` as well:
`onset_min_run_sec` (the `0.05 s` sustained active run a caller onset must
clear, applied by `first_active_sec`) and `agent_onset_lookback_sec` (the
`0.10 s` window before onset checked for "was the agent talking at onset?").
Neither affects the per-frame active/threshold decision the frame dump records.
Every threshold the scorer uses is a named, overridable parameter -- there are
no hidden constants in the scoring path.

### `hotato scan` defaults (`ScanConfig`, separate from the scorer)

`hotato scan` and `hotato check` decide which candidate moments to list with
`ScanConfig` (`src/hotato/scan.py`). It sits above the scorer: `hotato check`,
`run`, `--expect` and the goldens read `ScoreConfig` / `VADParams` only, so the
scorer defaults above (`turn_end_silence_sec` 0.20 s, no `speech_range_db`) do
not change with the scan listing. `ScanConfig.legacy()` is the listing before
these rules (every onset, every gap, every tail).

| Parameter | Default | Meaning | Source |
|---------------------------|---------|---------|--------|
| `turn_end_silence_sec` | 0.70 s | caller must stay quiet this long for the turn to count as ended in the scan walk | inside LiveKit 0.5 s, Pipecat 0.8 s, Vapi 0.4-0.8 s; value tuned on the dev set |
| `speech_range_db` | 30 dB | a frame further than this below the channel's own speech peak (99.5th percentile) is not speech; `None` turns it off | tuned on the dev set |
| `min_overlap_sec` | 0.25 s | a talk-over or agent start with less overlap is not listed; both are judged on all the time in which both voices are heard, from the start until one of them gives up the floor: the speech after a short pause counts, the pause does not. An agent that starts in a pause of the caller is judged on its reported overlap, that pause included; one that starts within the detector's tail pad (0.15 s) after a caller sound is not listed | bracketed by Vapi 0.2 s and LiveKit 0.5 s; value tuned on the dev set |
| `backchannel_max_sec` | 1.0 s | a caller burst this short that the agent talks through is a backchannel, not listed; a caller sound this short inside a wait ("hello?", a cough, a click) does not end the wait | Ward and Tsukahara 2000; Gravano and Hirschberg 2011 |
| `overyield_max_sec` | 0.5 s | the agent stopping for a burst this short is a note, not listed: right for a "stop", wrong for a "yes". It is listed when the sound has no voice's pitch (`min_voiced_share`), or when the stop is a slow yield | tuned on the dev set |
| `same_start_sec` | 0.2 s | an agent that begins no later than this after the caller had not yet heard the caller; if it then stops within `yield_ok_sec` it gave way, and is not listed | the shortest gap taken for a reaction to speech (Heldner and Edlund 2010) |
| `yield_ok_sec` | 0.75 s | the agent stopping within this long of a longer burst is a barge-in working, not listed | tuned on the dev set |
| `slow_yield_max_sec` | 1.5 s | the agent stopping later than `yield_ok_sec` and within this, counted from any word of the cut-in, is a slow yield, listed whatever the burst length | tuned on the dev set |
| `slow_yield_min_quiet_sec` | 0.5 s | the agent must stay quiet this long for that stop to count | tuned on the dev set |
| `burst_bridge_sec` | 0.25 s | caller fragments closer than this are one burst; a pause this short in either voice (a breath, a comma) neither ends a talk-over nor starts a new one, and a talk-over is measured across it. The same holds for a longer pause of the agent that is not a stop (below) | tuned on the dev set; Brady 1968 fills pauses under 200 ms, NIST speaker-segmentation scoring merges same-speaker segments under 0.3 s |
| `comma_pause_sec` | 0.35 s | words of one caller cut-in this close are one incident at its first word; a short sound further ahead of it than this is not its start | 0.25 s, the shortest pause heard as a hesitation (Goldman-Eisler 1968), plus 0.05 s hidden at each side by line noise |
| `min_burst_sec` | 0.05 s | a caller burst shorter than this is a click | the engine's `onset_min_run_sec` |
| `min_voiced_share` | 0.10 | a caller sound over the agent in which less than this share repeats at a voice's pitch is a noise on the line: listed if the agent stopped for it, otherwise not; `None` turns it off | noise reaches 0.10; about 99 in 100 clips of real speakers are above 0.33, and 3 of 3,483 were under 0.10. A word can end without a pitch, so the whole sound is judged, not the part under the agent |
| `noise_max_sec` | 1.5 s | a caller sound longer than this stays listed even without a pitch: a whisper has none either | a cautious limit, not tuned |
| `noise_over_floor_db` | 20 dB | a caller sound closer than this to its channel's background stays listed: the background hides the pitch of a real voice | without it 6 of 126 real spoken events in noise 10 dB down were lost; with it none |
| `pitch_share` | 0.20 | caller sound closer than `noise_over_floor_db` to its background, of which less than this share around a moment (0.25 s to each side) repeats at a voice's pitch, is noise and not the caller; `None` turns it off | in one street recording 0.13 or less had a pitch, in words spoken over it 0.21 or more |
| `pitch_background_max` | 0.20 | where the background itself has more pitch than this (a cafe), or is steady, nothing is left out so | the street recording measured 0.02, at most 0.20 in one call; a cafe 0.23 or more |
| `pitchless_min_sec` | 0.30 s | a stretch without a pitch shorter than this is kept: an "s" or a "t" has none either | a cautious limit, not tuned |
| `merge_sec` | 1.0 s | overlap-kind candidates this close are one event, unless the second is a talk-over of its own: the agent stopped, or the caller's turn ended, between the two, and each has `min_overlap_sec` of both voices | tuned on the dev set |
| `unbounded_tail_min_sec` | 15 s | silence that runs to the end of the recording and is shorter than this is not listed as an agent that stopped | tuned on the dev set; Vapi's silence timeout default is 30 s, which does not give 15 |

One rule says whether the agent stopped, and it decides where a talk-over ends,
how long it is and whether the agent's next sound starts a new one. A silence is
a stop only if it is longer than `burst_bridge_sec` and the scorer's
`yield_hangover_sec` (0.20 s) of it is left after the detector's tail pad
(0.15 s): about 0.35 s in all. A shorter silence is a pause. Low sample rates
need this: at 8 kHz a soft "s" is lost and looks like a silence of 0.3 s, and
the call must read the same as at 16 kHz. A lost sound longer than that still
reads as a stop.

A response gap ends when the caller speaks again for longer than
`backchannel_max_sec`, not only when the agent replies. Gap, yield and stop
times are read from the last frame of energy, without the detector's tail pad
(about 0.15 s), so a reported gap or time-to-yield is not inflated by it.

Moments the walk finds but does not list (a cut-in the agent yielded to
promptly, a backchannel it talked through) are returned in the scan result
under `unlisted`, each marked `"listed": false` and not counted in
`total_candidates`: the evidence a did-it-yield or did-it-hold check reads.

"Tuned on the dev set" means chosen on the development data: the 24 calls in
`bench/precision` (12 real Vapi calls, 12 generated calls), which
`bench/precision_eval.py` scores, and the development half of the labelled
TurnFault-2ch synthetic sets that `bench/precision_heldout.py` scores (even call
numbers, `--part validation`). Every figure quoted is read on the held-out half
(odd call numbers, `--part test`), which no value was chosen on. One exception
is stated in `docs/VALIDATION.md`: between two versions of the rule that keeps
a caller's resumed sentence one talk-over, the one kept was picked after both
halves were read. Both sets are reported side by side in the changelog and in
`docs/VALIDATION.md`. Results on those sets are measured on speech from one family of
voices and one generator, so read them as a check against over-fitting the 24
calls, not as a field accuracy.

What `scan` does not count on purpose: a brief caller burst the agent talks
through. It is shown ("1 short overlap (0.71 s) not counted: could be an
"mm-hm" or a "stop"; listen at 1.50 s", `short_overlaps` in the JSON), never
counted, and no report says that the caller did not interrupt. It is acoustically the same as a backchannel, and also as a quiet
interruption (`corpus/vapi-defaults` script 10, "half-volume interrupt", is
one). Two cues were measured and neither was adopted: a re-attempt (the caller
starts again within a few seconds with no agent pause between) recovers that
call but multiplies false alarms on clean calls, because backchannels also come
in runs; and the optional transcript layer (`--transcribe`) is documented never
to change a timing result and needs `faster-whisper`, so it is not used. Where
a missed quiet interruption matters, score the moment with `hotato check`
or `--expect yield`, which does not use the scan listing.

The other half is a stop for one short word (up to 0.5 s). It is shown ("the
agent stopped for one short word, not counted: right if it was a "stop", wrong
if it was a "yes" or an "mm-hm"; listen at 2.00 s", `short_stops` in the JSON)
and never counted. Until 2.11.3 it was a warning. On test calls with a
Pipecat agent on its default settings, that warning came up on stops
for a "stop" or "no", which were right, and on stops for a "yes" or
"right", which were wrong: it did not tell the two apart. So a wrong stop for
one word is no longer an incident by itself. The silence after it still is.
To hold the agent to such a moment, listen and pin it by its time: `hotato pin
--stereo call.wav --onset 2.00 --expect hold --id one-word --out contracts`.

With a transcript that has times, `hotato check call.wav --words FILE` counts such a
stop when the caller only agreed, and leaves out one for other words. On the same 57
calls, with the words the agent's own recogniser heard, 26 of 41 wrong stops for an
agreement were found, against 9 from sound alone, and no further good turn was
flagged. The caller there says only "yes" or "right" to agree and "stop" or "no" to
interrupt, so real calls will do worse. The rules and their limits are in
[docs/AUTOPSY.md](docs/AUTOPSY.md#with-the-callers-words---words-file).

An answer begun too early is shown the same way. When the agent first speaks
0.5 to 2.0 s after the caller stopped (later is a slow reply), the caller goes on
over it within 1.5 s and for 1 s or more, and the agent stops within 0.5 s of that
and stays quiet for 0.5 s, the report says "the agent may
have answered before the caller had finished, not counted: it began in a pause
and stopped when the caller went on; listen at 1.80 s" (`pause_starts` in the
JSON). On the same test calls it marked some of the times the agent cut into a
caller's pause, missed others, and marked no other moment. It is not an incident
because a caller who had finished and cuts in at once looks the same, and no such
caller was in those calls.

### Keypad tones

A caller who presses keys makes telephone keypad tones (DTMF): one of four low
and one of four high frequencies at once. `src/hotato/_keypad.py` looks for them
on the caller's channel before the activity threshold is set, in windows of
40 ms. Two strong frequencies are not enough: the whole wave must be the sum of
those two steady tones, but for a common change in level, clipping, a constant
offset of the line, the noise a telephone codec adds, and noise as loud as the
line has around it. What is left must not repeat at a voice's pitch. Only the
samples of the tone are taken out, so speech right beside it keeps its level.
The report gives the times (`keypad_tones` in the JSON) and never the keys,
which can be a card number.

In doubt it is speech. Keypad tones that went through strong compression, such
as Opus at 48 kbit/s or less, are still taken for speech, and so are tones under
a voice or in loud changing noise: they can still give a false interruption. A
tone that went through two different telephone codecs in turn (mu-law and A-law)
is mostly taken for speech too, because what they leave over is as loud as a
quiet voice under the tone. A voice more than about 36 dB quieter than the tone
over it can be lost with the tone. `hotato check --onset`, `--score-yield` and
saved tests do not look for tones and count them as sound.

### When a recording is not judged

`src/hotato/signal_check.py` asks, for every two-channel recording, whether each
voice is clear enough on its own channel for the answer to be trusted. The result
is the `signal_check` block (`judged`, `message`, `faults`) of `hotato check`,
`hotato scan` and the folder report. A clean call has no faults and prints
nothing.

| Fault | Measured | Not judged when |
|---|---|---|
| a voice too quiet against its background | the level its loudest 0.30 s reaches, minus the 30th percentile level of the channel | under 10 dB over steady noise (10th to 30th percentile within 2 dB), under 26 dB over noise with bursts (2 to 4 dB); wider than that the quieter part is speech, and nothing is concluded. A party who talks nearly all the time fills that part too: when it repeats at a voice's pitch (80 to 400 Hz) it is speech, and the 2nd to 8th percentile is read instead. Also when the background itself, though not a voice, was counted as talking |
| a voice recorded too quietly | the same loud level | under -60 dBFS, the activity gate |
| one voice on the other's channel (crosstalk) | a fixed gain and delay (up to 0.5 s) at which the other voice is heard | the receiving party's own speech stands less than 18 dB above the copy (75th percentile levels), or there is under 0.30 s of it. Without `--onset`, a quieter copy is taken out and the call is judged on what is louder than it. The fault is reported with its level |

A lasting sound with a pitch behind a voice, such as other people talking or a hum,
passes the noise test. The call carries the warning `background_sound`, for the caller
or the agent, when no fault above and no left-out noise was found on that channel and
all of this holds: the recording has at least 5 s; the quiet half-seconds are at least
6 dB under the loud ones; in at least 95% of the recording there is sound at most 22 dB
under the loud parts and at most 6 dB under the quiet ones, and above -60 dBFS; at least
15% of the quieter sound has a voice's pitch; and at least a quarter of it was counted
as talking. The findings, their severity and the exit code stay, and the call can be
pinned only when you name the time yourself with `--onset`. The level in the warning
compares the loud and the quiet half-seconds; in 201 of the 234 warned calls below it was
within 2 dB of the true gap between the speaker and the background sound.

Measured in December 2026 on calls mixed by a program: the voices of the bundled calls,
7 to 16 s, 8 kHz, with a hum or other voices 8 to 20 dB under the caller or the agent for
the whole call. "Changed" means that an incident came, went or moved by more than 0.3 s.
The last column counts the changed calls that got neither this
warning nor any other fault described in this section.

| Sound | Behind | Calls | Changed | This warning | of these changed | Changed and no fault named |
|---|---|---|---|---|---|---|
| none | - | 80 | 0 | 0 | 0 | 0 |
| a hum of 60 to 300 Hz | caller | 200 | 95 | 48 | 47 | 28 |
| a hum of 60 to 300 Hz | agent | 200 | 76 | 79 | 63 | 3 |
| 3 to 32 voices with their own pauses | caller | 160 | 137 | 31 | 30 | 82 |
| 3 to 32 voices with their own pauses | agent | 160 | 110 | 26 | 25 | 64 |
| 3 to 32 voices, pauses cut out | caller | 160 | 88 | 24 | 24 | 24 |
| 3 to 32 voices, pauses cut out | agent | 160 | 83 | 26 | 25 | 8 |

**hotato named no fault in 178 of the 418 calls that other voices had changed, and in 31
of the 171 that a hum had changed. So no warning does not mean a quiet room, and nothing
about the sound stops you from pinning a finding of such a call: listen to it first.**
Some of these calls still got the notice that the two channels may be swapped. Voices that
pause are missed most when there are few: with three, 67 of 68. The hum of 60 Hz made for
this table never got this warning, because its pitch is lower than a voice's; of the 34
such calls that it changed, 27 got one of the other faults.

This warning never appeared on 1,600 channels without a crowd or a hum, among them people
who hardly pause and steady noise. Singing, music under the voice and a very echoing room
can give the warning. It has not been measured on real calls.

The 10 dB and 26 dB limits were set on 864 calls made by adding noise to
synthetic two-channel calls: over steady noise every answer was wrong below 8 dB
and every answer was right from 10 dB. The clean labelled calls measure about
42 dB or more.

The 18 dB for crosstalk is a choice: a sentence 12 dB quieter than that party's
usual speech is then still 6 dB above the copy. With two equally loud voices a
copy 20 dB down or more passes that test. A call in which nothing was found after
a copy was taken out is "not judged" at any level, because the copy may be what
hid it. The same goes for one in which only silences were found.

Traffic behind the caller comes and goes as speech does, so its level cannot tell
the two apart. Its pitch can: a voice has one. Sound near the caller's background
without a pitch is left out (`pitch_share` above), and the call says how many
seconds were (`noise_left_out`; its `left_out` lists where, in seconds). A whisper goes with it, so such a call is
no pass: without a finding that counts it is "not judged". That is the price: of
87 test calls with a Pipecat agent, some with street noise put in, 9 are not judged
for this reason alone, and in 5 of the 9 less than 2 s were left out. `hotato check --onset` and saved tests count all
sound on the caller's channel, so such a call can be pinned only at a moment you
name. On 57 test calls with a Pipecat agent the findings that match no fault fell
from 34 to 8, and the bad turns found rose from 14 to 15 of 73 (measured in
December 2026 on the development code after 2.11.1, before and after this change).

It was set on one street recording and then checked on others: 96 made calls a
place, a real voice cutting in 10 and 16 dB above the noise. "Kept" counts the
cut-ins listed over a quiet background that are still listed over the noise.

| Noise behind the caller | Kept, before and after | Overlaps listed elsewhere, before and after |
|---|---|---|
| street | 75 and 76 of 80 | 150, 11 |
| park | 72 and 73 of 78 | 157, 117 |
| square | 73 and 72 of 80 | 157, 117 |
| metro | 72 and 73 of 78 | 146, 127 |
| bus | 73 and 73 of 80 | 121, 121 |

So it helps most in a street, less elsewhere and not on a bus. Over a phone line
(300 to 3400 Hz, 8 kHz) less traffic is heard as talking to begin with, and it
changes little. Whispers have no pitch and are lost more often: in the street 75 of
78 were kept before and 35 after. Every such call said that noise was left out or
that it was not judged.

What this does not catch: noise with a pitch (voices, music), noise more
than 20 dB above the background, one car on an otherwise steady line, noise on a
channel where the caller says nothing with a pitch, and loud typing (peaks 15 dB
under the voice). It can hide a talk-over or make one up
with no warning. Typing right before
the caller cuts in can put the start of the talk-over up to 2.7 s too early: a key
press and a short word ("no, no") last about as long, and dropping both would lose
real interruptions.

The level of a recording does not matter by itself: the same call from -6 to
-48 dBFS gives the same incidents at the same times.

What "not judged" does:

- `hotato check FILE` with nothing found exits 2 and still writes the report;
  with something found it reports it, says "not fully judged" and keeps exit 0.
  With `--fail-on`, an incident at that level is still exit 1, otherwise exit 2.
- `hotato check FILE --onset SEC --expect yield|hold` still prints the timing it
  measured. A pass becomes "not scorable" with the reason and exits 2; a fail
  stays a fail, exits 1 and carries the warning. When the caller's voice is found on
  the agent's channel, a passed `hold` is measured again with that leak silenced. If the
  agent then stops, the pass is "not scorable", exit 2, because the leak may be what was
  counted as talking on. An agent that did go on is sometimes
  not judged either, when it goes on about as quietly as the leak or pauses briefly.
  `hotato contract verify --replay` does not make this check. A failed `yield` stays a fail for that reason: such an agent did not
  stop. With the crosstalk warning, listen before you believe a failed `yield`. A leak
  can be found when at least 0.5 s of it, counted over the whole recording, is loud
  enough to hear and the agent is silent in at least 40% of that. If the agent talks over
  more of it, or the leak sounds dull or echoes, it can be missed without a warning, and
  a `hold` can pass an agent that stopped.
- A folder check lists the call as `[not judged]`, apart from `[clean]` and from
  `[silence only]` (one mixed channel, where only silences can be measured). The
  call leaves the Voice Stability Score unless it holds a critical incident.
  `--fail-on` exits 2 for it.
- The page, the folder report and the `--handoff` file say "not judged" too.
- `hotato pin` refuses a call in which crosstalk is found, because the contract scorer
  measures the raw channels and would count the copy as speech. `hotato contract create`
  does not refuse it.

### Step 1, per-frame RMS

Each channel is cut into 20 ms windows stepped by 10 ms. For each window the
linear root-mean-square amplitude is computed (`frame_rms`, `audio.py`). At
16 kHz this is a 320-sample window with a 160-sample hop, so `hop_sec` is
exactly `160 / 16000 = 0.01 s`; it is derived from the integer sample hop over
the sample rate, so it matches `hop_ms` exactly at common rates.

### Step 2, RMS to dBFS

Each linear RMS value is converted to decibels relative to full scale:
`dBFS = 20 * log10(rms)`, with a floor of `-120.0 dBFS` substituted before the
log to avoid `log(0)` (`to_dbfs`, `audio.py`). This is the per-frame `*_dbfs`
column in the frame dump.

### Step 3, per-channel energy VAD

For each channel independently (`energy_vad`, `vad.py`):

1. Sort the frame dBFS values and take the `noise_percentile` (10th percentile)
 as the **noise floor**.
2. The base **threshold** is `max(noise_floor + rel_db, abs_gate_db)`, i.e.
 15 dB above the floor, but never below the -60 dBFS absolute gate.
3. **Dynamic-margin guard:** if a channel is almost never silent (e.g. an agent
 talking the whole clip), the 10th-percentile floor lands *inside* speech and
 would push the threshold above the speech itself. So compute
 `cap = max(dBFS) - dyn_margin_db`; if `cap` is above the absolute gate, lower
 the threshold to `min(threshold, cap)`. This cannot rescue a genuinely silent
 channel, because the guard only fires when loud content exists above the gate.
 The cap is also the scorer's noise ceiling: once a channel's noise floor
 climbs to within `dyn_margin_db` of its loudest frame the verdict flips
 rather than degrades; `docs/BENCHMARK.md` ("Noise floor and the verdict
 cliff") gives the measured flip points and the opt-in `--snr-gate-db`
 scorability gate.
4. A frame is **raw-active** when its dBFS ≥ the threshold.
5. **Hangover:** after any raw-active frame, keep the channel active for
 `round(hangover_sec / hop_sec)` more frames, 15 frames (150 ms) at the
 defaults, so brief inter-word gaps do not fragment one utterance.
6. **Tail trim** (`trim_tail_to_raw`, default on): a second track is kept in
 which each run ENDS at its last raw-active frame. The hangover does two jobs
 and only one is wanted everywhere. Between two energy frames it bridges a gap
 between words, and both tracks keep that. After the last energy frame it marks
 silence as speech, which is right for asking *is this channel active here* and
 wrong for asking *when did this run end*. Presence questions -- onset, input
 health, burst counts, the scan walk -- read the padded track; boundary
 questions -- overlap, the yield point, the caller's turn end -- read the
 trimmed one. Both are in the frame dump.

The resulting threshold and noise floor are constant across frames for a given
channel and are recorded verbatim in the frame dump.

### Step 4, caller onset

If a caller onset label is supplied (scenario `caller_onset_sec`, or `--onset`),
it is used directly. Otherwise the onset is the start of the caller's first
sustained active run, the first run of at least 0.05 s of active frames
(`first_active_sec`). The label is preferred because on mixed or noisy audio the
first energy is not always the caller. `onset_idx` is `round(onset / hop_sec)`,
clamped into range. No label and no detectable caller speech means there is no
caller event to score: the recording is reported not scorable (`scorable: false`
with a plain reason), never scored against frame 0, and a single-recording run
exits 2.

### Step 5, the three barge-in signals

Computed in `score_channels` (`score.py`):

- **`agent_talking_at_onset`**, was any agent frame active in the 0.10 s up to
 and including onset? If not, on a should-yield expectation there is nothing to
 yield: the event is reported not scorable (`scorable: false`, with the reason
 in `not_scorable_reason`) rather than passed or failed, and a single-recording
 run exits 2. The input is what is wrong (onset time, channel mapping, or
 expectation), and it is reported as such.
- **`did_yield`**, scanning from onset up to `onset + max_search_sec` (300
 frames), the first frame where the agent goes quiet and *stays* quiet for
 `yield_hangover_sec` **and** the caller held the floor within
 `caller_proximity_sec` (±50 frames) of that quiet point. The proximity
 condition is what stops an agent that merely finishes its own sentence seconds
 after an isolated backchannel from being scored as a barge-in response.
 A pause the agent talks on after is then taken out (Step 5b).
- **`time_to_yield_sec`**, `(yield_frame - onset_frame) * hop_sec`, floored at
 0; `None` if the agent never yielded within the search window.
- **`talk_over_sec`**, count of frames from onset to the yield point (or to the
 end of the search window if it never yielded) where the caller and the agent
 were *both* active, times `hop_sec`. Both tracks here are the TRIMMED tracks
 (`VADResult.active_trimmed`): the hangover still bridges gaps between words,
 but each run ends at its last frame of measured energy rather than a hangover
 later. Against a label placed at the raw end of speech energy the measured end
 therefore sits late by at most one hop and the measured start early by at most
 one frame; the bias is deterministic and one sided
 (see docs/BENCHMARK.md, Quantization).

### Step 5b, paused and went on

People and voice agents pause for half a second in the middle of a turn. Step 5
reads such a silence as a yield whenever the caller is nearby. `pause.py`, in
hotato's own layer, refuses it when all three hold:

- the agent was talking before it and talks again after it, in a run of at least
 `onset_min_run_sec`;
- it is shorter than `PAUSE_MAX_SEC`, 0.70 s;
- when the agent comes back the caller's turn is over: the caller is silent, in
 a silence long enough to end a turn by `turn_end_silence_sec`. The last 0.20 s
 of the caller's sound counts as over (`PAUSE_TAIL_SEC`) when the agent talks on
 past it, so a next sentence that begins while a "right" is still dying away is
 no stop. A sound on the agent's channel that ends with the caller's does not
 count as talking on: it can be the caller's own voice, leaked.

The search then goes on from where the agent came back, so a yield later in the
window is still found, and `time_to_yield_sec` and `talk_over_sec` are measured
to that later point. An agent that comes back while the caller still talks for
longer than that did stop for the caller: still a yield. A silence that runs to the end of the
recording is still a yield.

0.70 s is the silence that ends a turn in the scan layer
(`ScanConfig.turn_end_silence_sec`), and 0.20 s is the shortest time taken for a
reaction to speech (`ScanConfig.same_start_sec`). Neither was fitted to the clips
below.

`signals.pause` is present only when a pause was refused. It lists each one and
keeps the reading it replaced (`counted_as_yield`).
`run_single(short_pauses_yield=True)` turns the step off. The step covers a
two-channel recording or a caller/agent pair; a diarized mono recording and a
transcript are scored without it.

Measured on moments of the AMI Meeting Corpus: people talking to people. The
labels were mined from the word timings and not reviewed by a person, and one
speaker is in both halves. The script that mined them is not in this repository.
The table was made before the 0.20 s was added. Each cell is how many read as a
yield:

| Moments | Step off | Step on |
|---|---|---|
| Holds, 6 meetings used to settle the rule | 102 of 146 | 55 of 146 |
| Real yields, same meetings | 45 of 48 | 45 of 48 |
| Holds, 6 other meetings, scored once afterwards | 82 of 113 | 48 of 113 |
| Real yields, same other meetings | 40 of 43 | 40 of 43 |

**What it does not fix.** 48 of those 113 holds, and 3 of the 7 in
`corpus/real`, still read as a yield. Their silences last 0.70 s or longer, or
end while the caller is still talking, and timing alone does not separate
them from a real stop. The other side of the rule: an agent that is cut off for
under 0.70 s by a caller who has already finished now passes a hold.
`signals.pause` still shows it.

### Step 6, the two latency (endpointing) signals

Pure timing on the same two VAD tracks, no second model (`score.py`):

- **`caller turn end`**, the first frame at/after onset where the caller goes
 quiet and stays quiet for `turn_end_silence_sec`, measured on the trimmed
 track so the turn ends where the caller's energy did. `None` if the
 caller never activates after onset or is still talking when the clip ends.
- **`agent response onset`**, skip any agent speech already in progress at
 onset (the pre-caller turn or the yield tail), then the first frame the agent
 becomes active again. `None` if the agent never starts a fresh run.
- With both defined, `lead = turn_end_frame - response_onset_frame` (positive
 when the agent starts *before* the caller finishes). If `lead` exceeds
 `premature_tolerance_sec` (5 frames), `premature_start_sec = lead * hop_sec`
 and `response_gap_sec` is null. Otherwise `premature_start_sec = 0.0` and
 `response_gap_sec = max(0, response_onset - turn_end) * hop_sec`. Both are
 null when not derivable from the tracks, never fabricated. Reported values
 are rounded to the millisecond (3 decimal places of seconds).

### Step 7, two additive, opt-in cross-checks: echo and resume

Both live entirely in hotato's own layer (`echo.py`, `resume.py`), never in
the vendored `_engine`, and both add an optional `signals` block without
changing `did_yield`, `seconds_to_yield`, or `talk_over_sec` for any existing
recording.

- **`signals.echo`** (`echo.py`), computed on every scored event. Leaked TTS
 (an agent that hears its own audio back on the caller channel) is, by
 construction, a delayed, scaled copy of the agent's own envelope. The check
 is a deterministic cross-channel coherence: at each lag from 0 up to
 `DEFAULT_MAX_LAG_SEC` (0.5 s), take the cosine similarity between the caller
 frame-RMS envelope and the agent envelope shifted by that lag; `coherence`
 is the best (highest) cosine found, `lag_sec` is the lag it occurred at, and
 `echo_suspected` is `coherence >= DEFAULT_COHERENCE_THRESHOLD` (0.7) with at
 least `_MIN_OVERLAP_FRAMES` (8) of overlap. Independent speech (real
 turn-taking, backchannels) does not correlate with the agent's own envelope
 at any lag, so it scores low. `--echo-gate` (opt-in) holds an
 echo-suspected yield out of the verdict (`scorable: false`) instead of
 counting it as a clean pass; without the flag the primary verdict is
 unchanged and `signals.echo` is still reported. `hotato check --diagnose` and the
 single-run text output print a WARNING for every echo-suspected yield.
- **`signals.resume`** (`resume.py`), present only on events where the agent
 yielded. From the agent's own VAD track, look for a fresh onset within
 `DEFAULT_RESUME_WINDOW_SEC` (4.0 s) after the yield: `resumed` is whether one
 is found, `resume_gap_sec` is the seconds from yield to that onset (`null`
 if it did not resume). `restart_suspected` flags whether the longest
 contiguous agent run at or after the resume onset reaches
 `DEFAULT_RESTART_MIN_SEC` (2.0 s), the timing fingerprint of re-answering a
 whole paragraph from the top rather than finishing the interrupted clause.
 Whether the resumed words literally repeat the earlier ones is a transcript
 question, explicitly out of scope: `restart_suspected` is a run-length
 heuristic on timing, not a text diff.
- **`agent_stop_no_caller`** (`scan.py`, not part of the scored envelope: a
 `hotato scan` candidate) surfaces the companion timing fact: the agent went
 from active to quiet with zero caller energy anywhere in
 `caller_proximity_sec` on either side, so nothing on the caller channel
 explains the drop. It is a candidate for self-truncation, endpointing
 mis-fire, or an upstream (LLM/TTS) cutoff, not a verdict; label it with
 `hotato pin --expect hold` (or `yield`, if that silence was in
 fact correct) to turn it into a scored fixture.

## Why it is reproducible

- **Deterministic** given `(audio, ScoreConfig)`. No randomness, no network, no
 hidden state. The bundled fixtures are themselves rendered deterministically
 from a seed derived from `sha256(scenario_id)` (`render_examples.py`), and CI
 re-renders and diffs them to prove byte-stability.
- **Every threshold that drives the active/threshold decision is a named,
 overridable parameter** on `ScoreConfig` / `VADParams`, and the resolved
 values are echoed back in the frame dump's `config` block.
- **Every frame and every derived index is inspectable.** `--dump-frames PATH`
 writes, per frame: `t_sec`, `caller_dbfs`, `agent_dbfs`, `caller_active`,
 `agent_active`, and the constant `caller_threshold_db`,
 `caller_noise_floor_db`, `agent_threshold_db`, `agent_noise_floor_db`
 (`frame_dump`, `score.py`). Nothing the scorer decides is off the record.

### Worked example: re-deriving `did_yield` and `talk_over` by hand

The excerpt below is illustrative of the dump shape; run `--dump-frames` on your
own file for real values. Assume the defaults (`hop_sec = 0.01`), a caller onset
label at `2.40 s` (`onset_frame = 240`), and these constant thresholds from the
dump header: caller threshold `-55.0 dBFS`, agent threshold `-52.0 dBFS`.

```
 frame t_sec caller_dbfs caller_active agent_dbfs agent_active
 240 2.40 -18.4 True -21.1 True
 288 2.88 -19.0 True -20.7 True
 289 2.89 -20.2 True -48.9 True (hangover tail)
 290 2.90 -21.5 True -71.3 False
 ... (agent dBFS stays below -52 through frame 310) ...
 310 3.10 -20.8 True -69.4 False
```

Re-derive `did_yield`: agent was active at onset (frame 240), so the question is
meaningful. Scanning from 240, the agent first drops below its threshold at
frame 290 and stays below it for at least 20 consecutive frames (through 310), 
that satisfies `yield_hangover_sec`. The caller is active within ±50 frames of
290, so the proximity condition holds. Therefore `did_yield = True`,
`yield_frame = 290`, and `time_to_yield_sec = (290 - 240) * 0.01 = 0.50 s`.

Re-derive `talk_over`: count frames from 240 up to the yield frame 290 where
`caller_active AND agent_active`. In this excerpt that is frames 240 through 289
inclusive, 50 frames, so `talk_over_sec = 50 * 0.01 = 0.50 s`. Every one of
those booleans is just `dbfs >= threshold` (plus hangover), which you can
recompute yourself from the two dBFS columns and the header thresholds.

## Aggregate statistics: one definition each

The `report`, `team`, and `export` surfaces summarize many events with mean,
median, p90, and p95. All four come from one stdlib implementation
(`src/hotato/_stats.py`, `dist_summary`) so every published aggregate is
re-derivable by hand:

- **mean** is the arithmetic mean (`statistics.fmean`).
- **median** is `statistics.median` (p50).
- **p90** and **p95** are linear interpolation between closest ranks (the
 definition NumPy calls "linear"): sort the values ascending, let
 `pos = q * (n - 1)` for `q` in `{0.90, 0.95}`, then
 `p_q = v[floor(pos)] + frac * (v[floor(pos) + 1] - v[floor(pos)])`.
- **Rates are fractions**, never a percentage: a pass rate of 8 of 8 reads
 `1.00`. That keeps every aggregate in the same unit system as the
 measurements and leaves no door open to an accuracy-percentage reading.
- **Empty input returns null.** No aggregate is ever fabricated from zero
 measurements, and fewer than two runs is stated plainly rather than drawn as
 a trend.

`team` and `export` pool `response_gap_sec` (dead air before the agent
speaks, defined above) across every scored event into the same `dist_summary`
shape already used for talk-over and time-to-yield. `--max-response-gap`
turns the pooled p95 into a latency SLA gate: the run exits 1 exactly when the
pooled p95 exceeds the bound, the same pass/fail contract as
`--max-talk-over` and `--max-time-to-yield`, just pooled instead of
per-event. A plain export (no `--max-response-gap`) still writes a
byte-identical `envelope.json` to a run with none of this stage's work
applied; the p95 and gate live only in the printed summary and the returned
manifest.

## Optional neural cross-check (non-reference)

The energy VAD above is the **reference**: every published, golden, and bundled
number comes from it, deterministically. Hotato also ships an **optional,
opt-in, explicitly non-reference** neural VAD backend so you can re-run the *same*
turn-taking timing math over a learned speech track and compare, a direct answer
to "this is just energy VAD, rebuildable in a weekend."

- **How to use it.** Install the extra and pass the flag on your *own* recording:
 `pip install 'hotato[neural]'` then `hotato check call.wav --backend neural`.
 The default is `--backend energy`. The `--suite` self-test **always** scores
 with energy (it is the reference), so `--backend neural` is ignored there.
- **What it is.** Silero VAD (MIT), run locally/offline. The engine itself keeps
 zero third-party dependencies and never imports a model; the backend is injected
 behind one shared interface, so an open-weight turn-detector (e.g. LiveKit's
 Smart-Turn) can be plugged in the same way. It returns the **identical**
 `VADResult` shape as the energy backend, `active`, `hop_sec`, `threshold_db`,
 `noise_floor_db`, aligned to the same hop grid. A neural model has no dB
 threshold, so `threshold_db` / `noise_floor_db` are **synthesized**: they are the
 energy-domain description of the *same* audio, reported for inspection only; the
 neural `active` decision is a learned speech probability, not a dB crossing.
- **What it changes, honestly.** It **tightens onset precision** on clean speech
 (a learned boundary can beat a fixed dB threshold on some audio). It does **not**
 close the energy-vs-intent gap: a cough, a laugh, a door slam, or crosstalk still
 carries speech-band energy, and *any* single-channel VAD, energy or neural, can
 mark it active. Whether a sound is a genuine bid for the turn is not decidable
 from one channel's activity alone. **No accuracy percentage is claimed for either
 backend.** Neural is a flagged cross-check, not a new source of truth.
- **No silent fallback.** If the `[neural]` extra is absent, `--backend neural`
 raises a clean, explicit error and exits non-zero, it never quietly scores with
 energy and presents it as the neural result.
- **Verification status: verified against the real model.** Executed in this
 repo with silero-vad 6.2.1 (ONNX weights bundled inside the package, inference
 through onnxruntime on CPU, fully offline; note silero-vad itself depends on
 torch, so the extra installs it). Properties that hold, measured over the
 bundled 8 and the 40-scenario gold suite:
 - **Contract holds end to end.** The real model returns the identical
   `VADResult` shape as energy, on the same hop grid, through the public scorer.
 - **Deterministic.** Two full sweeps over all 48 fixtures produced
   byte-identical JSON, for both backends; single recordings are likewise
   byte-identical run to run.
 - **Reference untouched.** With the extra installed, energy outputs are
   byte-identical to energy outputs without it, and the frozen bundled 8
   verdicts are unchanged.
 - **On the synthetic fixtures the two tracks diverge, and that divergence is a
   property of the fixtures.** The renders are shaped noise built for the
   energy reference; a speech-trained model assigns them near-zero speech
   probability (identical through the ONNX and torch paths), so at Silero's
   default threshold the neural track is empty there and the timing math
   reports no yield on any of the 48. This measures the fixtures, not any
   agent. Point the neural cross-check at real recordings. (Measured on the
   earlier shaped-noise renders; the bundled and example clips are now
   text-to-speech, see `examples/speech/README.md`.)
 - **On a real-speech recording** (a dual-channel barge-in fixture assembled
   from a recorded human utterance) both backends returned the same yield
   verdict; the measured yield timing differed (energy 0.65 s including its
   0.15 s hangover, neural 0.18 s, because a speech model segments the word
   gaps that the energy hangover bridges). One recording, reported as a timing
   observation, not an accuracy claim.
 - **Sample rates.** Silero accepts 8000 Hz, 16000 Hz, and integer multiples of
   16000 Hz (silero-vad decimates those itself and returns timestamps in the
   original sample coordinates). Any other rate fails with an actionable
   resample message from the seam. The energy backend measures at any rate.
 The real-model tests run automatically when the `[neural]` extra is installed
 and skip cleanly when it is absent (`tests/test_backend.py`).

## How validity is measured, not claimed

The bundled fixtures are synthetic: two text-to-speech voices (a caller and an
agent, Kokoro-82M; see `examples/speech/README.md`) placed on the exact segment
boundaries declared in each scenario's `reference_render` block
(`caller_segments_sec`, `agent_segments_sec`, and an optional `continuous` flag
whose lines keep no inner pause, so the active track equals the rendered
boundaries to within one hop). The generated suites and classes under `corpus/`
are band-limited, syllable-modulated noise rendered from the same kind of block. Because the true
boundaries are known exactly, the scorer's **own measurement error** is
computable, and that is what to report, rather than an accuracy score:

- For a timing signal (onset, yield time, response gap), report
 `|measured - true|` in **milliseconds**, per scenario. The true value comes
 straight from the segment boundaries: true onset is the caller's first segment
 start; true yield time is the agent's segment end minus onset; true gap is the
 agent's next segment start minus the caller's turn end. Expect a residual on
 the order of the hop plus the hangover smear on trailing edges, read it, do
 not average it away.
- For `did_yield`, report a **confusion matrix** against the scenario `category`
 labels (`should_yield` vs `should_not_yield`), four cells: correct yields,
 missed yields, correct holds, phantom yields. Keep the cells separate.

**Never aggregate these into a single accuracy percentage.** A missed hard
interruption and a phantom yield on a backchannel are different failures with
different fixes; one blended number hides exactly the distinction the tool
exists to surface.

State plainly what the synthetic battery is for: it proves the plumbing works
end-to-end and catches regressions (a threshold change that moves a number shows
up immediately against the frozen golden output). It is **not** production audio
, no real accents, codecs, packet loss, or room acoustics. For validity on your
system, bring **10-15 of your own labelled calls** (two-channel where you can
get it) and run them through the same `hotato check --onset ... --dump-frames` path; see
`CONTRIBUTING.md` and `docs/CORPUS-GOVERNANCE.md`.

## Say-do verification methodology

Everything above describes the audio timing scorer. Say-do verification is
the other deterministic lane: it checks what the agent *said* (transcript)
against what the backend *did* (recorded evidence), and it reads recorded
artifacts, never audio energy.

- **Authority 1 is the trace.** `tool_call`, `tool_result`, `tool_error`, and
 `http_result` assertions read only the ingested `hotato.voice_trace.v1`
 spans. A span is the evidence a
 tool ran or an HTTP exchange happened; an agent's own words claiming it
 happened can never satisfy these kinds. `outcome` combines span
 sub-predicates with transcript phrases into the say-do check itself: the
 agent said "your refund is on its way" *and* the `issue_refund` span is in
 the trace.
- **Deterministic, no model.** Every `assert.v1` kind is a regex, checksum,
 or span/dict lookup (`src/hotato/assert_.py`); every result carries
 `deterministic: true`, and `run_assertions` is byte-stable across repeated
 calls on identical input. The model-judged rubric lane is structurally
 quarantined in its own count and never blends in.
- **INCONCLUSIVE without evidence.** An assertion whose required input is
 absent (no trace, no transcript) reports `INCONCLUSIVE`, never a guess, and
 `inconclusive_policy: fail | refuse` turns that into a gate so missing
 evidence fails loudly in CI.

**Worked example: the reference-agent suite.**
`examples/reference-agent` is the runnable ground truth for this lane: a
375-run offline suite (25 scenarios, 5 caller behaviours, 3 audio
environments) where each scenario's deterministic `agent_mock` renders
`tool_call` spans (Authority 1) and a post-call state sandbox (Authority 2).
Four scenarios carry seeded agent defects (a refund claimed but never
issued, identity skipped before a lookup, an escalation never handed off, a
declined payment handled wrong), and the suite surfaces each as an outcome
or policy FAIL from trace and state evidence alone. Two seeded runs write
byte-identical conversation artifacts, pinned by
`tests/test_determinism_reference.py`.

**Where the five dimensions stand.** The dimensions (outcome, policy,
conversation, speech, reliability) are scored lanes: each Failure Record
carries all five, each with its own status and never a blended score
(`src/hotato/failure_record.py`). Timing (the conversation
and speech lanes) is the dimension family with a frozen physics benchmark:
measurement error against rendered and hand-labelled ground truth
(`docs/BENCHMARK.md`). Say-do (the outcome and policy lanes) is the
dimension family with deterministic trace evaluation, grounded by the
reference-agent suite above. Reliability aggregates repeated runs as
`pass@1` / `pass@k` / `pass^k` on its own axis.

## How to verify a score on your own recordings

1. Run `hotato check call.wav --onset SECONDS --expect yield --dump-frames out.json`. Read the per-channel
 `*_threshold_db` and `*_noise_floor_db` from the header, and confirm
 `threshold = noise_floor + 15 dB` (or the dynamic-margin cap, or the -60 dBFS
 gate) matches your levels.
2. Scan the `*_dbfs` and `*_active` columns around the reported onset, yield,
 and gap indices and confirm each `active` flag is just `dbfs >= threshold`
 carried forward by the 150 ms hangover. Re-derive the signal by hand as above.
3. If the VAD is mislabeling your audio, tune and watch the numbers move
 predictably: raise `rel_db` or `abs_gate_db` if line noise is marked active;
 lower `rel_db` if quiet speech is missed; raise `hangover_sec` if one
 utterance fragments into several; adjust `yield_hangover_sec` /
 `caller_proximity_sec` to match how long *your* callers pause. Re-dump and
 confirm the thresholds and active flags moved as expected.

If you disagree with a number, the frames are on the table and every threshold
is yours to change. That is the point: a measurement you can audit, not a
verdict you have to trust.
