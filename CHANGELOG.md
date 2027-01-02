# Changelog

All notable changes to Hotato are recorded here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and
the project aims to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Every entry reports millisecond measurement error and a confusion matrix. See `docs/BENCHMARK.md`.

## [2.12.1](https://github.com/attenlabs/hotato/compare/v2.11.3...v2.12.1) (2027-01-01)

2.12.0 was tagged but not published: two of its tests failed on GitHub, one on Windows and one on macOS. 2.12.1 is the same code with those tests corrected. [docs/TRUST-GALLERY.md](https://github.com/attenlabs/hotato/blob/main/docs/TRUST-GALLERY.md) now shows what this version prints; four of its nine outputs came from an older one.

**Read this before you update.** Update hotato everywhere your tests run, your build included, before you save new tests: 2.11.3 and earlier judge a test saved by this version by an older rule and do not say so. What can change in your build:

- A `hold` or `yield` test can get another verdict, and a `hold` test in noise can end with exit 2.
- Exit 2 comes more often, where a result was only partly known: `hotato check --fail-on critical` on a noisy call, `hotato scan --against` with a call that could not be judged, a folder with a subfolder that cannot be read, and `hotato ab` when a test changed during the run or a variant could not be built.
- The turn-taking checks in Python and pytest fail a call that could not be judged.
- They also stop where they passed without looking at the current call: two Pipecat sessions with one `record_path`, a second session without audio, a limit of NaN or infinity, or an empty suite name (`pytest --hotato-suite=`).
- `hotato check` refuses `--expect`, `--max-talk-over`, `--max-time-to-yield`, `--onset` and `--dump-frames` where it ignored them, exit 2. That is without `--onset` or a scored `--out`, or together with a flag for the whole call such as `--platform`. For a folder, `--no-fail` together with `--fail-on` is refused too.
- `hotato pin --promote ... --expect yield` saves the test with the limits of a pin made from a finding (`hotato pin apx-...`): 1.5 s to stop and 1.5 s of talk-over. `hotato pin --stereo ... --onset` still saves only the limits you give. A test saved this way can now fail where it passed.
- A replay stops with exit 1 when the agent answers one frame twice.
- A second `hotato monitor run` on the same store stops.
- For some two-channel platform recordings the other side is now taken for the caller.
- `hotato prove --replay-agent` saves its proof in another folder.
- Some files, folders and options that were accepted are now refused.

Which side of a two-channel platform recording is the caller:

- Where nothing says which side is the caller, the left channel is still taken. The result now says it was assumed and names `--caller-channel`.
- An Amazon Connect automated-menu (IVR) recording is now read with the caller on the right, so its results can change.
- A Kore.ai session with only separate `caller` and `agent` tracks now stops. 2.11.3 scored the first track as the whole call. A `mixed` file, or one with no channel name, is scored as before.
- `capture.score` in Python now raises `ValueError` when both channels hold the same sound. It returned a result before, sometimes a pass.
- With platform input (`hotato scan --from`, `hotato ingest`), two different values of `--caller-channel`, or of `--agent-channel`, now stop the command. Where 2.11.1 knew the option, it took the last one; for some platforms, such as Vapi, Twilio and Retell, it refused `--caller-channel` as unknown. So does a side that contradicts the one hotato knows for a recording, such as a Vapi file that hotato builds itself from the two voices.

Where `hotato prove --replay-agent` saves its proof:

- It is now `.hotato/proofs/proof-replay/`. It was `.hotato/proofs/proof/`, where the next run without an agent replaced it. `--name proof` keeps the old folder, where a replay and a run without an agent still replace each other's proof; hotato now says so in one line on standard error. `--out` works as before.

Everything else:

- The report's headline for a late stop now gives the time until the agent stopped. After a short caller word it gave the time both talked: 0.24 s for a stop after 0.83 s. The line below it was right.
- **A recording whose header ends before its sound does is now refused.** A 60-second file whose header says 8 seconds was judged on the first 8 seconds, without a word, and could pass. `hotato check` now exits 2 and says how much sound follows and how to export the whole file; a folder still reports its other calls. Tags and less than half a second of other bytes behind the stated end are ignored as before.
- `hotato check --rank`, `hotato pin` and `hotato contract create` no longer load a whole two-channel recording into memory. On an hour-long call at 8 kHz, without numpy, each needed about 2.8 GB and now needs about 130 MB. The results are the same.
- `hotato check --format csv --fail-on ...` no longer ends with exit 2 and no message when the first moment cannot be judged: it says why, and still prints the findings of the whole call. `events.csv` and `envelope.json` hold one moment, which can pass while the command fails; both now also give the result of the whole call, and the `report:` line names the file that was written.
- The warning that a recording is very quiet, or that both channels hold almost the same sound, is now also in the `--handoff` page and JSON and in `hotato scan`. It was only in `hotato check`.
- The JUnit file of `hotato contract verify` and `hotato prove` reported no failure for a saved test that was changed after it was pinned but kept its timing. The command ended with exit 1, so a build that read only the file was green. Such a test is now a failure in the file, with the reason. The job summary lists it too, and the pull request comment no longer says "Guarding".
- The JUnit file of `hotato suite run` left out a failing test whose assertions carry no dimension; it is now listed under `ungrouped`. A control character in the name of a test no longer makes a JUnit file unreadable.
- The job summary names a saved test whose embedded assertion fails, and the pull request report no longer counts that assertion as one more contract. The pull request comment draws no timeline when no timing was measured.
- `hotato check FOLDER` no longer calls a recording "clean" when the caller and the agent may be on swapped channels: it says "swapped?", and the page of such a call says to check the channels first and shows no PASS. Naming the caller with `--caller-channel` settles it. A one-channel recording with findings now says that only silences were measured.
- A tag (`LIST` or `bext`) at the end of a recording with no stated length is no longer read as sound. It could add a finding in the last second.
- The refusal of a severity gate for sound that leaks between the channels no longer claims a delayed copy: a constant offset on one channel can cause it too. The message says what to check.
- **New: `hotato check call.wav --words call.json` reads the caller's words beside the sound.** A "yes" that agrees and a "stop" that interrupts sound alike. FILE is the call as Vapi, Retell or ElevenLabs returns it, or a list of lines with times. The words can add a finding, such as "Stopped for an agreement", also when the caller spoke in a short pause between two of the agent's sentences or in a noisy room. They take one out only when the file's lines match the voices well enough to confirm that it is this call's, and the report says which moment and why. A handoff or an `--out` copy holds none of the words, except a page written with `--include-audio`, which holds the call itself. See `docs/AUTOPSY.md`.
- **Fewer warnings, and fewer catches.** An agent that stops for one short word (up to 0.5 s) is now a note, not a warning: "right if it was a "stop", wrong if it was a "yes" or an "mm-hm"; listen at 2.00 s" (`short_stops` in the JSON). On test calls with a Pipecat agent the warning came up on right stops and on wrong ones, so it told nobody which was which. On labelled synthetic calls no planted fault is lost. Those wrong stops are now only noted. A stop for a sound without a voice's pitch, such as a click, is still listed, and so is the silence after a stop. A gate that counted these warnings (`--fail-on warning`) can now pass.
- A `hold` test could pass an agent that wrongly stopped, because steady noise or chatter on the agent's channel was taken for its voice. Such a recording is now not judged, exit 2. In noise that loud, many recordings in which the agent did keep talking are not judged either, and so are a few clean ones in which it goes on very softly. This applies to the verdict on a single recording (`hotato check --onset`, `hotato.sdk`, the pytest plugin), to `hotato prove --before --after`, and to tests that call your agent (`hotato prove --replay-agent`, `hotato ab`). Failures and `yield` results stay as they were, and `hotato prove` on saved contracts without a new call scores them as before.
- **A `hold` test could pass an agent that had stopped**, when the caller's own voice was faintly on the agent's channel too and was counted as the agent talking on. When hotato finds such a leak and the pass may rest on it, the call is now not judged, exit 2. It can miss one, and the test can still pass, when the agent talks over most of the leak, pausing only for a moment, or when the leak sounds dull or echoes. An agent that does go on is sometimes not judged either, when it goes on about as quietly as the leak or pauses briefly. This applies to `hotato check --onset`, `hotato.sdk`, the pytest plugin, `hotato prove --before --after`, `hotato prove --replay-agent` and `hotato ab`. **`hotato contract verify --replay` does not make this check** and can still pass such an agent: use `hotato prove --replay-agent` where a leak is possible. There, exit 2 is right, but the job summary, the pull request comment and the contract files (`--contracts-junit`, `--contracts-result`) still call such a test failed. A `yield` test on such a call is scored as before: it can fail an agent that stopped, with the crosstalk warning when the leak is found. Export each voice on its own channel to avoid both.
- A `hold` test could fail an agent that kept talking. The agent paused for 0.38 s between two sentences and went on while the last 0.07 s of the caller's "right" was still heard, and that counted as a stop. The last 0.20 s of the caller's sound now counts as over when the agent talks on past it. This applies to `hotato check --onset`, `--score-yield`, `run_single` in Python and new contracts. A `yield` test that passed on such a pause now fails. Contracts you already pinned keep their verdict; pin the call again to move it. New ones carry another `scorer.config_marker`, which 2.11.3 and earlier do not know: they count every short pause in such a contract as a stop, without a warning. So update hotato everywhere your tests run, your build included, before you save new ones. Of the 7 real clips in `corpus/real` in which the speaker rightly kept the floor, a natural pause now reads as a stop in 3, where 2.11.1 read 4 that way: in `ami-en2002b-bc-1049` the speaker pauses for less than 0.70 s and goes on while the last 0.20 s of the listener's word is still heard. This is a count on these 7 clips and says nothing about other recordings.
- Two findings of `hotato check` and `hotato scan` said the opposite of what happened. An agent that paused for 0.41 s and talked on over a "stop" was reported as one that had stopped. It now reads "Did not stop when interrupted", with "agent went silent for 0.41s, then talked on". Such a finding is a warning, so `--fail-on warning` fails on it as before and `--fail-on critical` does not, and `hotato monitor` now counts it as a missed interruption. An agent that stopped for a word the caller said at a pause in the agent's own turn was "Started before the caller finished". It now reads "Stopped after the caller cut in (talk-over)". Which moments are listed has not changed. The JSON has `paused_and_went_on_sec`, `resumed_own_turn_after_sec` and `stopped_after_sec` in `agent_reaction`.
- `hotato check`: ECHO SUSPECTED no longer states as a fact that the caller's channel is a copy of the agent's audio, or that the agent was right to keep talking. Two people who speak in the same rhythm can look the same, so it now says that timing cannot tell and asks you to listen to that moment. The result and the exit code are unchanged.
- The CI files that `hotato init` writes, and `docs/CI.md`, now say that a pinned test contains the call's audio.
- `hotato check --onset --format json` and the `envelope.json` of a CSV export have a new field, `process_exit_code`: 0 pass, 1 fail, 2 not judged. `exit_code` keeps its 2.7 meaning and can be 0 for a recording that hotato refused, so a script that reads only that field takes a refusal for a pass. Read the new field instead.
- New note, never counted: "the agent may have answered before the caller had finished, not counted: it began in a pause and stopped when the caller went on" (`pause_starts` in the JSON). On test calls with a Pipecat agent it marked some such cut-offs, missed others, and marked no other moment. A caller who had finished and cuts in within 1.5 s of the answer looks the same; none of those calls had one.
- Traffic behind the caller is no longer taken for the caller. Sound near the background without a voice's pitch is left out, and the call says so: "11.4 s of noise on the caller's channel is as loud as talking and was left out, so a whisper or a quiet word can be missed" (`noise_left_out` in `signal_check`). Such a call is no pass: with a finding that counts it fails as before, without one it is "not judged", and `hotato check CALL.wav --fail-on critical` exits 2 (without `--fail-on` only when nothing at all was found). In `hotato scan --against` it counts as not judged with or without a finding, so one such call in either run makes the whole comparison `not_judged`: exit 2, or 1 with `--fail-on-worse` when another call is worse. 2.11.3 compared such a call. Noise was left out of 9 of 87 test calls and nothing else kept them from being judged; street noise had been put into some of the 87. On 57 test calls with a Pipecat agent the findings that match no fault fell from 34 to 8 (measured in December 2026 on the development code after 2.11.1, before and after this change). It helps most in a street, less in a park, a square or a metro, and not on a bus or in a cafe. A whisper in street noise is lost more often than before. A moment in such a call can be pinned only when you name it with `--onset`. A noisy call takes longer to check: 30% and 45% in two measurements. `--onset`, `--score-yield` and `--format csv` still count every sound and do not name the noise. `ScanConfig(pitch_share=None)` turns it off.
- The turn-taking checks (`check_recording`, the pytest fixture, the Pipecat and LiveKit integrations) and the OpenTelemetry export no longer pass a call that was not judged. Until now only a call with nothing found was refused; one with an unrelated finding, such as a short silence, passed. The report has the reason in `not_judged`. An agent that went silent for about 0.4 s or longer and then talked on does not fail `barge_in`, as in 2.11.1. If it starts again while the caller is still talking, it can still fail `talk_over`. The live recorders (Pipecat observer, LiveKit reporter, realtime recorder) now write the report of such a call too, so `hotato monitor` lists it; before, they raised an error and wrote none when nothing was found. A simulated phone call that was not judged no longer passes its turn-taking rule. One in which the agent only paused and talked on now counts as an agent that did not stop: it fails a rule that the agent must stop, and passes a rule that it must talk on.
- `hotato check` never writes a result over a file it reads: the recording, transcript, trace, cost file, or the saved result and config of a `--fix-plan`. 2.11.3 replaced the recording with `--onset 1.0 --dump-frames call.wav`, the cost file `cost.json` with `--handoff cost.html`, and the saved result or the config when the `--out` of a `--fix-plan` named it. It now exits 2 and leaves the file as it was, also when the name is a link or one that hotato chose itself.
- A caller who says one word, pauses at a comma and goes on is no longer taken for a one-word reply, so an agent that stopped at the comma is not listed.
- An agent that begins within 0.2 s of the caller and stops within 0.75 s gave way, and is no longer listed as a talk-over.
- When each voice leaks onto the other's channel, the second leak is looked for again once the first is taken out. The first could hide it, and then turns of the agent were listed as critical barge-ins.
- A sound of up to 1.5 s on the caller's channel is no longer listed as an interruption when less than a tenth of it has a voice's pitch and it stands at least 20 dB above the background, as a crackle does. If the agent stopped for it, it still is. A short whisper, and rarely a short spoken word, can be left out too. The moment stays in the JSON under `unlisted`, with `"caller_voice": false`.
- An agent that comes in just before the caller takes a breath, and talks on over the rest, is listed as a talk-over. It was missed.
- An agent that starts over the caller, hesitates for about 0.2 s after a first sound shorter than 0.25 s, and then talks on over the caller is listed as a talk-over, dated from its first sound. It was missed, although a shorter or a longer hesitation was listed.
- A late stop in a recording with a single exchange is no longer marked as an echo of the agent when the caller came in later than any echo delay and the two sound waves do not match.
- A wait that the agent or the caller ends is listed on the length it reports. One of 2.07 s was measured but not listed, although the limit is 2.0 s.
- `docs/AUTOPSY.md` gave the wrong rule for a critical barge-in. The code asks for both: the agent talks past 0.815 s, and does not go quiet within 3 s.
- An agent that stops within 0.75 s of a real cut-in is no longer listed as a barge-in when the report itself says 0.62 to 0.75 s: the limit was held against a stop time with a tail pad in it. On labelled synthetic calls `hotato scan` lists fewer moments that hold no fault, and finds the same faults as before.
- `hotato check` gives the same answer with and without numpy. No limit moved, but with numpy the two sound waves are now compared over the same part of the call as without it, so a call close to the leak limit can get another answer than in 2.11.1.
- The `--handoff` file no longer holds a hash of the recording's file name (`source_file_name_hash`): a name that can be guessed could be confirmed from it. The recording's own fingerprint stays.
- The handoff page asks for a retest only when it holds a retest command, and the command it gives names the channels when the caller is not on the first one.
- The MCP `check` tool says which channel has no detected speech, where it said only "Check failed".
- The pull request example in the getting started guide replays the pinned caller, as the README's does. Without that line it re-scored the saved clip and stayed red.
- A call that ends without a reply no longer says "the agent took 2.70 s to respond", and no setting is suggested for it. A wait the caller ends by speaking again says so. An interruption near the end of a recording no longer says the agent "did not go silent within 3.0s" when less than that was recorded.
- Dashboard: the slow-reply rate counts only replies that were measured. A wait the recording ends without a reply raised it before; it is still counted as a slow reply on its call. The slow-reply fault is titled "Silence of 2 to 5 s on the call", which is also true on a one-channel recording.
- A barge-in or talk-over found where noise is counted as talking can no longer be pinned. `check` warned that it could be invented, and still offered the pin. A moment you name yourself with `--onset` can be pinned as before. For calls sent by this version, the dashboard no longer offers a pin that `check` refused.
- The guide to `hotato check` shows a recording that ships in the repository, so its commands and output can be repeated. The guides, messages and reports no longer name documentation pages that do not exist.
- The report page's count of times the agent started before the caller had finished is titled "Agent cut in on the caller". It was "Talk-over: agent cut in", and its 0 read as if a missed interruption had no overlap.
- An HTML or Markdown report on a named moment (`hotato check --onset ... --out`) of a recording whose label asks for an audio credit now carries it, marked "Audio credit." The page that `hotato check` writes without `--onset` carries none. This holds for a two-channel recording laid out as in `corpus/real` (`audio/ID.example.wav` beside `scenarios/ID.json`) and for a report over such a scenarios folder.
- The pull request report (`hotato pr comment`, which the GitHub Action also writes to the job summary) and the JUnit file of `hotato suite run` say why a check failed in the share-safe words that Failure Records already use, for example "The declared post-call state was not satisfied." They quoted the full reason, which can hold a phrase pattern, a tool argument or the value a lookup was filtered by. The full reason stays in the result JSON. Verdicts and exit codes stay.
- `hotato pr comment` cuts an absolute path, or one that leaves the folder, to its last part, and so does the JUnit file of `hotato suite run` for a scenario that still lacks a line of the caller's. A result made with an absolute path showed it in full, with the user name in it.
- When a made-up caller never says a fact that its scenario declares, `hotato` names the fact and no longer its value. The sentence also goes into the JUnit file of `hotato suite run`.
- A replay through `vapi:` or `elevenlabs:` could keep half a sample across an interruption, so agent audio that started afresh after it was recorded one byte off. That takes 16-bit audio sent in pieces of an odd number of bytes: a rare case, found by reading the code and not tried on a live account.
- **One interruption is no longer listed twice because the sample rate is low.** `hotato check` and `hotato scan` listed one interruption twice at 8 kHz and 11 kHz and once at 16 kHz: a low rate loses a soft "s" of the agent, and the silence of about 0.3 s it leaves was taken for a new start. A silence of the agent that is too short to be a stop (under about 0.35 s) no longer splits a talk-over, and it counts in `overlap_sec`, which can be longer than before. The bundled demo call and made calls now give the same findings at 8 to 48 kHz. A real call with a moment close to a limit can still differ from one rate to another: a low rate loses soft sounds, and that can move a pause or an overlap across the limit.
- **Keypad tones are no longer taken for the caller talking.** A caller who pressed keys while the agent spoke gave a false critical interruption. `hotato check` and `hotato scan` now leave those tones out of the caller's speech, and the report says when they were heard, never which keys ("keypad tones on the caller's channel, not counted as speech: 1.00-1.12 s"; `keypad_tones` in the JSON, only when there are some). In doubt a sound stays speech: a tone under a voice, in loud changing noise, or after strong compression (Opus, low-rate MP3 or AAC) still counts as the caller talking. So do most tones that went through both telephone codecs, mu-law and A-law, one after the other. `--onset`, `--score-yield` and saved tests count every sound as before. A check of a one-hour call takes about 15% longer.
- A caller who cuts in just before, during or after a pause of the agent of about 0.2 s, while the agent then talks on, is listed as a missed interruption. It was missed, although a shorter or a longer pause was listed.
- An agent that starts over a caller who goes on after a breath of up to 0.25 s is listed also when the caller then says only a little more (1 s or less). That last part alone was taken for a short "mm-hm" and left out. The other way round, two short sounds of the caller with such a breath between them, 1 s or less together, now count as one short "mm-hm", so an agent that starts over the second one can be listed no longer.
- An agent that makes a short sound, pauses for less than about 0.35 s and then talks over the caller is judged from the moment the caller came in. If it then stops within about 0.6 s, it gave way in time and is not listed; it was listed as a start over the caller.
- Two talk-overs within one second are two findings when the agent really stopped, or the caller's turn ended, between them and each has at least 0.25 s of both voices. Only the longer one was listed, so a call can have more findings than before.
- When `hotato check` warns that the two channels look swapped and you have not said which side is the caller, its report no longer names a setting to change: a swap turns that advice round. The times, severities and exit codes stay, and the option to run again with is shown. The report of one recording says at each finding that it holds only if the left channel is the caller; a folder says it once. The JSON has it as `advice_withheld`. Scoring one named moment (`--onset`, `--expect`) is unchanged and still names a setting.
- The same holds for a call whose channels only `hotato pin` doubted: the side taken as the caller talks much more than the other but does not clearly speak first, for example because the start of the recording is cut off. `hotato check` named a setting there, and with the sides swapped it was the wrong one. For a caller who really talks most, add `--caller-channel left` to get the setting; the report says so. The times, severities and exit codes stay.
- The files of `hotato check --handoff` carry the moments that were heard and not counted, such as two short "stop"s over the agent, with their times and the request to listen (`not_counted` in the JSON). They said only "No incidents were found in this call.", while the report on screen showed those moments.
- **Other people talking, or a hum, behind the caller or the agent can now give a warning.** Such a sound can be counted as that person talking, so `hotato check` and `hotato scan` can move an incident or invent one, and they said nothing. When hotato notices it the report says so, and the call can be pinned only when you name the time yourself with `--onset`; findings, severities and exit codes stay. A handoff file of such a call holds no retest command. It misses many: of the made-up calls that such a sound had changed, hotato named no fault in 178 of 418 with other voices and 31 of 171 with a hum, and nothing about the sound stops a pin there. Not tried on real calls (METHODOLOGY.md).
- When background sound was counted as somebody talking, `hotato check` on a call and the report on a folder name no setting to change for that call and ask you to listen to the moment first. The times, severities and exit codes stay. In the JSON of `hotato check` the `fix` list is empty and `channel_mapping.advice_withheld` gives the reason. With `--onset`, where you name the moment yourself, the setting is still named.
- When the caller speaks last and nobody answers before the recording ends, the finding now says that this is only the recording running on if the call was over by then, for example after a goodbye. The severity still goes by the length of the silence: by sound alone, an agent that died looks the same.
- **`hotato monitor` no longer misses an alert when the tenth call is a clean one.** The share rules judge nothing before ten calls. One dead-air fault in the first ten is 10% and reaches the limit, but the alert was sent only if the tenth call had a fault itself. An alert that could not be sent is now also tried again on the next call when that call is clean, as `docs/MONITOR.md` says.
- **`hotato monitor` tries again when one channel does not take an alert.** With two channels, one that worked was enough: the alert counted as sent and the other channel never got it. Now the channel that failed is tried again on every cycle for up to 24 hours, also when no new call comes in, and the alert log says how it ended (`RETRIED` or `GAVE_UP`).
- `hotato monitor` keeps its count when it is stopped at the wrong moment. A stop between the file of a call and the saved state left that call out of the shares for good. A line of the alert log that was cut off by such a stop no longer swallows the next one.
- `hotato monitor` finds a call that is listed late. A finished session that appeared in the folder, or a call that the platform listed, after a newer one was passed over for good. Each cycle now lists again from one hour before the time of the newest call and scores what it has not scored.
- A `hotato monitor` rule whose condition changed starts afresh, also under the same `id`. It kept the calls counted for the old condition, so it could alert or stay silent because of them.
- After the computer's clock is set back, the pause between two alerts of a `hotato monitor` rule no longer lasts until the old time is reached again. In a folder of sessions, new ones are still found only once their time is past that of the newest one seen.
- Two `hotato monitor run` on one store no longer overwrite each other's state: the second stops and says that another monitor is working there.
- `hotato monitor` leaves a two-channel call that is too unclear to judge, and has no critical finding, out of its shares. It counted as a clean call, so three failed calls in ten judged ones could stay under the limit of 25%.
- **Two replays into one folder no longer score each other's recording.** `hotato contract verify --replay`, `hotato prove --replay-agent` and `--variants` wrote a recording and then read it again to score it. If another run had put its own in that place in between, an agent that talks over the caller could pass with the recording of one that stops. Each run now scores its own recording. The folder still keeps only the one of the run that finishes last: use `--replay-out` to keep both.
- **A replay against a local agent (`cmd:`) or a bridge (`ws://`, `wss://`) stops at a second answer to one frame.** The second answer was taken as the answer to the next frame, so an agent that also left out a later one could pass. The replay now breaks off with the reason (exit 1). Two cases stay open: a second answer that hotato reads only after it sent the next frame cannot be told apart, and one that a bridge sends some time after its last answer is not seen. After its last answer a bridge may still send text; only `{"type": "error"}` fails the replay.
- **A subfolder that cannot be read is no longer left out without a word.** `hotato check FOLDER`, `hotato scan FOLDER` and `hotato analyze FOLDER` gave their numbers without its calls, so a month with one unreadable day could show 100/100. They now stop and name the folder (exit 2). Trash, snapshot and other folders that a system keeps for itself on a drive, such as `lost+found`, are passed over as before.
- The `ELEVATED` line of `hotato scan FOLDER` (a fault is more frequent than in the last run) counts only calls that are in the score, in both runs. It also counted faults in calls that could not be judged, so it could appear without any increase, or stay away when there was one.
- `hotato check FOLDER` uses `--caller-channel` and `--agent-channel`. It ignored them and took the left channel as the caller.
- `hotato scan --from synthflow` fetches recordings again. Synthflow turned off the old recording links on 14 December 2026; hotato now asks its new recording endpoint. `hotato connect --setup synthflow` no longer lists the download by hand. Checked against Synthflow's documentation, not with a live account.
- A pass of `hotato prove --replay-agent demo` or `hotato contract verify` against hotato's own demo agent now says that your agent was not tested: in its first line and in every report it writes. Verdict and exit code stay; the JSON has it as `replay_notice`. The README badge for such a run is grey.
- A test that expects the agent to stop (`--expect yield`, or a saved test) now fails when the agent stops and then talks over the same caller turn again for more than 0.815 s. It passed. That is the limit at which `hotato check` calls a talk-over critical, but the test counts only the time when both are heard; `hotato check` also counts short pauses in between, so it can call one critical that the test lets pass. The reports give this as the reason. Tests saved by earlier versions are judged by it too, so one can turn red without a change in your agent, and saving it again does not undo that.
- `hotato prove --brief` says why a check failed where the full output does, such as `agent did not yield; talk-over 2.50s`; with `--variants` it names the first failed one and counts the others. It gave a reason only for a replay that broke off or a call that could not be judged. The output of a pass stays as it was.
- `hotato prove --contracts` says more about a failure. A single `hold` test that fails on its timing now says that the agent was expected to keep talking; on a replay its timing line read like a good stop. If the agent was silent at the saved caller time, it says that. When several tests fail, the output gives the reason of one of them, and how many were changed after they were saved, without test names. Verdicts and exit codes stay.
- `hotato prove --variants` gives the reason when a variant fails only because the agent stopped and then talked over the caller again. It said "verdict did not pass".
- A saved test that a newer hotato made, with a timing rule this version does not know, is no longer judged by an old rule. `hotato prove` and `hotato contract verify` stop with exit code 2 and say to update hotato, also when the test is named inside another one (`timing_contract`). No released version has made such a test yet; this protects you when a later one does.
- `hotato pin ID#2` in a folder without that result suggests a command that keeps the `#2`. It left it out, and without a number `pin` takes the call's top critical barge-in or talk-over, which can be another incident.
- The README and `docs/COMPARE.md` compare hotato with kinds of tool, not with named products, and `docs/MIGRATE.md` drops its product table. Import and connection instructions still name the service.
- Fetching from Telnyx with a limit that is not a multiple of 250 could list calls twice and leave others out: a limit of 300 gave 250 different calls and 50 repeats. It now gives 300 different calls.
- A call that comes in while hotato reads a platform's list no longer makes it list one call twice and drop another. This could happen with Amazon Connect, Dialogflow CX, ElevenLabs, Genesys, Plivo, Retell, Telnyx, Ultravox and Vocode.
- hotato reads at most 100 pages of a platform's list (500 for Plivo). When it stops there, a note now says that calls may be missing; before, nothing did. This holds for Amazon Connect, Daily, ElevenLabs, Genesys, Kore.ai, Plivo, Retell, Telnyx, Ultravox and Vocode.
- Amazon Connect: hotato now always reads 100 contacts at a time, so it finds voice calls further back when most contacts are chats.
- `hotato check`, `scan` and `analyze` on a folder now say when they pass over a linked subfolder (symlink). They never followed one, but said nothing.
- `hotato improve` could keep a worse setting: when a round was tested on fewer calls than the first one, or when calls that could not be judged before now passed and hid a loss on the others. Such a round is no longer kept.
- `hotato ab` and `improve` with `--variants`: the output and the docs now say that the interval and the p-value are too sure, because the variants of one call tend to pass or fail together. The docs advised more variants against small samples; they now advise more calls. `improve` also says that the calls that chose a setting cannot prove it.
- MCP server: the tools `check` and `scan` told a coding assistant that exit code 0 is a pass. It only means that the check ran: a call with a critical incident, or a folder in which nothing could be read, ends with 0 too. The description now says so and names what to read. `pin` and `init` no longer call their exit code 0 a pass either.
- `hotato ab` counted a call for both agents although the caller's sound, the saved expectation or the pin had changed between the two runs. Such a call is now left out of both rates, and the text, `ab.md` and `ab.json` say why. A pin that was altered before both runs counts as before, with its note.
- A variant that could not be built, for example because the caller's channel has no speech to vary, counted as a failure of the agent. It is now not scored: `hotato ab` leaves it out and exits 2 when it could change the verdict, `hotato improve` leaves it out of the rate unless it could be built for the best setting so far, and the variants part of `hotato prove` is inconclusive (exit 2) where it failed (exit 1), unless another variant fails.
- `hotato ab` says so when A and B are the same command (`same_command` in the JSON). It then compares an agent with itself, and a winner is luck.
- `hotato ui --demo` stopped with "the demo requires a dedicated organisation" on every start after the first. It now opens the demo workspace as you left it.
- `hotato check --demo --all` prints `exit_code=1` and ends with 0, as before. It now says that the 1 is the score of its two calls.
- On Windows: `hotato check` stopped with an error when it had to print advice about swapped channels for a recording on another drive than the current folder; the replays `demo` and `demo:buggy` and the file that `hotato improve` puts in place of `{config}` failed when the path to Python or to that file held an apostrophe; and a compressed recording is refused when its WAV copy would get the same name in other letter case.
- **Turn-taking checks in pytest could pass without looking at the current call.** Repaired: the Pipecat `turn_taking()` block when two sessions wrote to one `record_path` (only the last was checked), when a second session had no audio, when the block was used again or `check()` was called before the last session ended, and when the test changed folder before the block ended; `recorder(path)` when a run had no audio and an older file stood at `path` (it is now moved to `path.previous` when the recorder is made); a LiveKit session without a recording in a job folder that held an older `audio.ogg`; and a limit of NaN or infinity.
- pytest: `--hotato-suite=` with an empty name, as an unset variable in a build gives it, ran no suite and passed. It is now an error, and so is an empty folder for a suite that runs. The two directory flags without `--hotato-suite` still run nothing, and pytest's header now says so. `--collect-only` no longer runs the suite.
- The LiveKit reporter and the Pipecat observer remove the earlier verdict from a folder they use again. A session that ended early left its events beside the old PASS.
- `LiveKitCallerSession`: when the test fails and closing the session fails too, pytest shows the test's own error first. A scoring run that was cancelled no longer cancels the shutdown of a LiveKit job.
- **`hotato check` no longer answers a question about one moment with a report on the whole call.** `--onset 7 --expect yield --max-talk-over 0.4 --out score.html` failed; with `--platform vapi` added, the limits were dropped without a word and the command ended with 0. `--expect hold` or `--max-talk-over` alone were ignored too. These are usage errors now.
- **A test pinned from a scan file has the usual limits.** `hotato pin --promote FILE#N --expect yield` left them out, so an agent that stopped late passed. The same moment pinned by its `apx-` name failed.
- **The replay command stored in a saved test carries the test's limits.** Without them, the command could pass on a recording that `hotato contract verify` fails. Tests saved earlier keep the command they have; `hotato contract verify` always used the limits. It stays the stricter of the two: when the channels may be swapped it refuses, where the replay command judges and adds a caveat.
- The retest command of `hotato check --handoff` also limits the time to stop (1.5 s), as the pinned test does. An agent that stopped late could pass it when the caller had gone quiet first.
- **A pin takes the moment you saw.** A scan or `check --rank` file now remembers the recording: when the recording has changed since, `pin --promote` stops and asks for a new scan. A pin command printed by `check --rank` still points to its own call after another call was ranked; with `--state FILE` the next ranking into that file replaces the first, as before. A scan with another `--min-gap` gets its own names, because one gap more or fewer moved the numbers of the findings behind it.
- The command that `hotato check --platform` prints for sending a call to engineering keeps the platform, so the page still names the setting.
- `hotato init starter --stack generic` no longer suggests a pin at 42.18 s of a recording that you may not have. It names your first recording, or says what to add.
- **A mistyped option no longer puts a key into the build log.** `hotato connect vapi --api-kex KEY` answered "unrecognized arguments: --api-kex KEY". The error now names the option and adds "(values not shown)". The same holds for a short form that fits several options, for an unknown command or a wrong choice that looks like a key, and for the programs of the team server.
- **A file name can no longer add a second command to a line that hotato gives you to copy.** The Markdown page of a Failure Record and the pull request report changed a backtick in a name to an apostrophe, which could end the quotes round it. The hint for a recording that cannot be judged did not quote the name at all.
- Commands that hotato prints now also work for file and folder names with a space, or with a dash in front, in `mock init`, `persona build`, `scenario`, `suite run`, `simulate`, the imports, `prove --contracts` and the fetched calls of a platform. On Windows such names stand in double quotes.
- The hint for a recording that cannot be judged keeps the side you named for the caller. Without it, the command judged the other side.
- A `check` or `pin` command for a moment known to the millisecond keeps the milliseconds; it was rounded to 0.01 s.
- The README shows the one line that adds turn-taking checks to a Pipecat Evals or LiveKit Agents test. Both are tested on the frameworks' own recorders, with pipecat-ai 1.19.0 and livekit-agents 1.9.7.
- `hotato judge assert --stereo` gave PASS or FAIL for a recording that `hotato check` refuses, for example a mono recording copied into both channels. An assertion on the timing of such a recording is now INCONCLUSIVE and says why `check` refuses it; add `--inconclusive-policy fail` to end with exit code 1 there. What the transcript or the trace decides alone still counts, unless a `when` or a formula ties it to the timing. A recording that `check` accepts, also one with a warning, keeps its results. The command now reads the recording twice, which takes longer on a long call.
- The guides no longer say that every saved yield test has time limits. `hotato pin --stereo` and `hotato pin --promote` save only the limits passed with `--max-time-to-yield` and `--max-talk-over`; without them a very late yield passes. The guide from a bad call to CI now checks the new recording with the limits of the saved test.
- Commands in the guides and examples that ended with an error now run: the fix plan, `scan --from vapi` and `scan --from twilio` for one call, a local Pipecat recording, and unpacking a saved test. The paths of downloaded recordings and the printed `hotato import` results match what hotato writes.
- `hotato simulate --list` printed a command that was removed in 2.0.0; it now prints `hotato judge assert`. The starter file of `hotato scenario init` and an error of `hotato simulate` also named a removed command; they now name `hotato scenario validate`.

## [2.11.3](https://github.com/attenlabs/hotato/compare/v2.11.1...v2.11.3) (2026-12-27)

2.11.2 was tagged but not published: three of its tests failed on GitHub, and one test job ran out of time. 2.11.3 is the same code with those tests and that time limit corrected.

**What your agent prints as an error stays out of the files you share.** When a replay broke off (the agent program stopped, did not answer in time or did not end cleanly), the last part of what it had printed to stderr was copied into: `proof.json` of `hotato prove --variants`; the files of `--contracts-result`, `--contracts-junit` and `--step-summary`; the HTML, JUnit and summary files of `hotato contract verify --replay`; the comment that `hotato pr comment` builds from such a result; and the failure records that `hotato record render` builds from it. `hotato prove --variants` also printed it, so it can be in a CI log. The Action uses several of these files, and its app mode (a test set fetched from the hotato app) put the text in the job summary, in an annotation and in the run it reports to the app. In its contracts mode the Action put it in an annotation too. If the program could not be started, its path was copied. For a `ws://`, `vapi:`, `elevenlabs:`, `livekit:` or `pipecat:` target the error text of the bridge or the platform was copied. 2.11.1 does this too. If such a text may hold a key or a name, look for `replay failed:` in those files (in `proof.json` it is under `why`), in CI logs, in the job summary, in annotations and in the comments. New ones hold a fixed sentence. The JSON result of `hotato contract verify --replay --format json` holds that sentence too, so whatever is made from it is clean. Only the text report that `hotato contract verify --replay` prints still shows what the agent printed: keep that to yourself, and use `--format json` where others can read the log.

**Read this before you update.** Comparisons that could not judge one of the two recordings used to say "fixed", "better" or PASS. They now say so and exit 2. **More recordings are refused than in 2.11.1**, including some real ones with a faint leak of one voice onto the other's channel:

- `hotato prove --before --after`: when either recording has an empty, too quiet or too noisy channel, or the same signal on both, the result is `not_scorable` with the side and the reason (could be FIXED or IMPROVED, exit 0). The same goes for a pair in which one voice leaks onto the other's channel so strongly that hotato cannot judge it, whether the recording would pass or fail: `hotato check --onset` already refuses such a pass. A fainter leak does not always stop the comparison, and the result can then be wrong. Record each voice on its own channel.
- `hotato prove` on saved runs and with `--replay-agent`: a PASS that rests on a recording that could not be judged is now INCONCLUSIVE, exit 2. So is a replay in which the agent's voice leaks onto the caller's channel (was FAIL, exit 1). A silent agent, or a real failure on another recording, is still FAIL, exit 1. An agent that returns the caller's own audio no longer passes.
- `hotato scan --against`: a matched call that was not judged, or that was refused, in one of the runs gives `not_judged` for the whole comparison (was better or same, exit 0; or worse when an incident was heard all the same, exit 1 with `--fail-on-worse` and 0 without). The other pairs are still listed, and one of them measured as worse still exits 1 with `--fail-on-worse`.
- `hotato ab`: a winner is named only if it would still win with every missing trial counted against it. Otherwise the verdict is `not_judged`. That exits 2 when a recording could not be judged, and with `--fail-on-worse` also when an agent did not complete its calls. With `--fail-on-worse`, a regression exits 1 if it stands even when every missing trial is counted against it; otherwise the exit code is 2 (was 1).
- `hotato prove --variants`: one variant that could not be scored makes the result INCONCLUSIVE (was PASS if the others passed).
- `hotato scan --against` on one-channel recordings still compares their silences and now says that talk-over was not compared. A call with one channel in one run and two in the other is not compared.
- `hotato scan --against FOLDER` uses `--caller-channel` and `--agent-channel` for the earlier folder too (was only for the current one).
- `hotato prove --tolerances` refuses a recording that could not be judged (exit 2).
- `hotato.compare.compare_recordings` in Python: `envelope.exit_code` of each side follows the verdict after these checks, not the one before them.

If a build turns red after the update, the output says what could not be judged and why. For a folder or a set of contracts it does not always name the single recording: run `hotato check` on each one to find it. Results saved by 2.11.1 already say what was not judged, so they follow these rules too. Older ones say only which calls were refused and which have one channel; the rest is read as before. Up to 2.11.1 a refused call was saved without its folder, so every call of that name that the saved result does not hold counts as refused.

- `hotato connect --setup elevenlabs` prints a recording scaffold for ElevenLabs (#315).
- `hotato connect --setup synthflow` prints how to turn on recordings in Synthflow, and how to download one now that Synthflow has turned off its old recording links (thanks @Amaann190, #320).
- `hotato check FOLDER --out DIR` writes the dashboard into the folder (was an error), and `--format html` is accepted with `--out`. `--out` refuses to replace a recording or another input file.
- Distribution summaries leave out NaN and infinite values, which could put the minimum above the maximum (thanks @TheCaptainUniverse, #310).
- The team server's scenario page and `hotato.sim_test.make_llm` in Python use a hosted model if `HOTATO_JUDGE_PROVIDER` names one and `HOTATO_JUDGE_EGRESS_OPT_IN=1` allows it. The models they pick when you name none are now `claude-sonnet-5-6`, `gpt-6-luna` and `gemini-3.5-flash-lite`. The old Claude model was retired on 30 November 2026 and fails, the old Gemini model was shut down on 1 December 2026, and the old OpenAI model ends on 14 January 2027. Set `HOTATO_JUDGE_MODEL` to choose your own. The default without a provider is still a local model.
- Models that take no `temperature` (Claude 4.7 and later, Gemini 3.5 and later, GPT-5 and later and OpenAI's o-series) no longer get one, also behind a gateway that keeps the model's name: Claude and OpenAI answer it with an error, and Gemini 3.5 Flash-Lite ignores it. A Claude or Gemini name that hotato does not recognise gets none either. `run_cases` then records the judge's `temperature` as null, not 0.
- A Claude reply that ends before any text (token limit or refusal) is reported as an error, not read as an empty answer.
- `hotato cloud push` refuses an address with an `@` anywhere in it before any request or name lookup, so a user name or password in the address is refused also when it holds a `/`, `?` or `#` (the token goes in `--token`). An `@` that belongs to the path is written `%40`; in the host part any `%` is refused too, except the `%25` in front of an IPv6 zone, and so is a backslash. An address whose port is no port number is refused before any name lookup, so `http://localhost:.other.example` no longer counts as this machine and gets no token over plain `http`. Its error lines name the scheme, host and port of an address and show `/...` for the path. It strips a line break at the end of the token, and says so in its own line when the token holds a control character or any line-break character (U+0085, U+2028 and U+2029 too), a character outside printable ASCII such as a no-break space, or has fewer than 8 characters.
- `hotato cloud push` also refuses text outside the brackets of an IPv6 host (Python 3.12.0 looked it up with the host), ends with one error line and exit code 2 when the answer is not HTTP, and reaches `localhost`, `127.0.0.1` and `::1` directly, never through `http_proxy`.
- `hotato cloud push` no longer follows a redirect: it exits 2, says where the server pointed and asks for the final address as `--url`. 2.11.1 followed some redirects and sent the token on.
- When they send a key, these now refuse, before any request, an address with an `@` anywhere in it, a `%` or backslash in its host part (except the `%25` of an IPv6 zone), text outside IPv6 brackets or a broken port, and a key in a request header that holds a line break or a character outside printable ASCII: `connect` for Millis, Kore and Genesys (which no longer stores such an address), `scan --from`, `monitor run`, `prove --candidate`, `prove --replay-agent` with `vapi:` or `elevenlabs:`, `import --api` for Vapi, ElevenLabs, Roark, Coval, Cekura and Bluejay, `judge run`, `load caller run`, `improve` and the other calls to a model server, simulated calls with OpenAI, Anthropic or Gemini, lookups in your own system, phone calls, and reading a platform's settings.
- A platform request or recording download that is redirected to another scheme, host or port now keeps only headers that cannot hold a secret (`Accept`, `Accept-Encoding`, `Accept-Language`, `User-Agent`, `Range`). 2.11.1 removed a fixed list of key headers and sent the others on.
- A recording download from an address that is not globally routable, such as one in `100.64.0.0/10`, is now refused. Loopback and private addresses were refused before.
- `hotato pin --unpack ARCHIVE --out DIR --force` now replaces only an empty folder or one that holds a saved check and nothing else. It refuses a folder with other files, a link, a plain file and the current folder or one above it. 2.11.1 deleted the folder and everything in it.
- `hotato pin --pack BUNDLE_DIR --out ARCHIVE` now builds the archive in a new file under a random name, so a link planted at `ARCHIVE.part` is left alone. 2.11.1 wrote through such a link: it overwrote the file the link pointed to and left `ARCHIVE` as a link to that file.
- The assistant server `hotato-mcp`, started in `/`, in the home folder or in a folder above it, now refuses the calls that read or write files there and says to start it in a project folder. In any folder it refuses a path to a hidden file or folder, such as `.env`, also when a suite names it; hotato's own `.hotato` is allowed.
- `hotato ab` could show a key in its output, `ab.md` and `ab.json`: when both commands held `--token=KEY` right before the first word that differs, that option was shown with its value. Only the name of an option is shown there now. If you share such reports, look through the old ones.
- An error message no longer repeats your command: `--agent` without `cmd:` in front, a command that starts with `KEY=value`, and a `--proposer cmd:` that did not start or did not finish. These messages held the whole command or its first word, so a key in it could stand in a build log. The same holds for a web address given where hotato expects a file: the error shows it without login and query.

## [2.11.1](https://github.com/attenlabs/hotato/compare/v2.10.0...v2.11.1) (2026-12-23)

2.11.0 was tagged but not published: two of its tests failed on GitHub. 2.11.1 is the same code with those tests corrected.

**Read this before you update.** A hold test can change from fail to pass, and a yield test from pass to fail:

- An agent that pauses for less than 0.70 s and goes on once the caller is done no longer counts as having yielded. This applies to `hotato check --onset`, `--score-yield` reports, `run_single` in Python and new contracts on two-channel recordings. The output says "not counted as a yield: the agent paused for 0.40 s and went on talking", and `signals.pause` holds the times. If the agent stops for good later, the time to yield and the talk-over are measured to that later stop. An agent that comes back while the caller is still talking still counts as having yielded. The incident list of plain `hotato check` does not use this rule: it still says how soon the agent went silent, even for a short pause.
- `hotato check` says "not judged" when a voice is too quiet, too noisy or could be hidden by the other voice on its channel. It exits 2 (was 0) if it found nothing. With `--fail-on`, a call or folder also exits 2 when such a call holds nothing at that level, for example warnings only under `--fail-on critical`. It is never scored as clean. The `--handoff` file and the MCP `check` tool carry the same reason, in `signal_check`; if `check` refuses a call for a loud leak, the MCP message names the leak. For a one-channel recording the `--handoff` file says that only silences were measured and that talk-over needs a two-channel recording.
- `hotato check --onset --expect` no longer passes a call it cannot judge: it prints the timing and the reason, and exits 2 (was 0). A fail still exits 1, with the warning. The same goes for `--out` reports, CSV and the `hotato_score` pytest fixture. Contracts are not affected.
- Contracts you already pinned keep the old reading and their verdict. Pin a call again to move it to the new one. `run_single(short_pauses_yield=True)` gives the old reading in Python.
- The JSON `exit_code` stays 1 on a hold that now passes, because 2.7 failed it. It is 1 on a yield test that now fails. (Corrected after the release: this line said 0.) The process status is right in both cases. In a script, read `summary.failed` or call `hotato.core.process_exit_code(env)`.
- In `corpus/real`, 2 of the 6 falsely failed holds now pass and all 6 real yields are still found. 4 of the 7 holds still fail. `METHODOLOGY.md` (Step 5b) has the larger measurement and what the rule does not fix.

- One interruption with a pause under 0.70 s in it is one incident, at any recording level. It is timed at its first word, unless that word is short and more than 0.35 s ahead of the rest. A short sound right before that word, such as typing, can be counted as its start (`METHODOLOGY.md`).
- One voice leaking onto the other's channel is taken out before counting. The call is marked, in folder reports too, and cannot be pinned. If no interruption was found, or the leak could hide the other voice (less than 18 dB under that party's own speech), the call is "not judged".
- A recording where one side talks nearly all the time is judged. It is not mistaken for noise.
- Loud steady hiss that is counted as talking is now reported, and the call is "not judged" or "not fully judged". A false talk-over used to come without a warning.
- The pin message for a silence in a call with crosstalk names the crosstalk, instead of pointing to other rows that cannot be pinned either.
- Short overlaps are shown with the time to listen at, and are not counted.
- Setting advice now depends on a listener confirming the interruption.
- The swapped-channels warning no longer fires on calls where both sides talk about equally. It also catches fewer real swaps: 135 of 186 on the repository's recordings, was 152 (`docs/CHANNELS.md`).
- `hotato pin` explains why its talk-over differs from the overlap in `check`.
- Folder checks list "silence only" and "not judged" apart from "clean".
- A battery that one setting cannot fix now says so and names what to try. JSON keys are unchanged.
- The README states where the yield verdict fails, and its quickstart replays against the bundled stand-in first.
- `init starter` and `init ci` now gate with `hotato prove --contracts`, with the same JUnit, JSON result and job summary.
- `check --demo --all` writes its report under `hotato-output/`.
- An unknown command shows the closest command and the `--help` list.
- `pin` run from another folder says where the finding is and what to type.
- `hotato ab --handoff FILE.html` writes a before/after page you can send: pass or fail, how long the agent took to first stop, and how long both talked up to that stop (or during the first 3 seconds, if it does not stop). It holds no audio, transcript, agent command, call id or path.
- `hotato ab` shows what each agent did when there is one pinned call, and `ab.json` has the timings of every pinned call.
- In the terminal, `hotato ab` says that one call is too few to compare pass rates, instead of "no difference detected".
- `hotato ab` says when its pass rate, which looks at timing only, counts a pinned call as held although a usable result is missing or another saved check failed.
- `hotato ab` counts two contracts that share an id as two calls. The second one used to replace the first in the pass rate.
- The commands hotato prints for you to copy keep the file, channels and settings you used, so they run as printed.
- When hotato refuses a recording, it names the real reason, and "See all" keeps the transcript's speaker roles.
- Two programs that save the same recording at the same time no longer fail on Windows.

## [2.10.0](https://github.com/attenlabs/hotato/compare/v2.9.1...v2.10.0) (2026-12-22)

**In short.** Steady line noise (street, fan, hiss) no longer reads as talk-over. Reports are safer to share: `--handoff` writes a summary with no audio. A replay now fails when your agent crashes, and shows how long the agent talked over the caller. Thanks to @kanalia7355 (Cartesia setup) and @haseemajaz (`connect --help`).

**Read this before you update.** These can change a passing job or a script that reads hotato's files:

- `hotato check call.wav` writes its report to `hotato-output/local/listen-apx-<id>.html`. It no longer writes `hotato-output/autopsy-apx-<id>.html`.
- `hotato check WAV --out PATH` writes the whole-call report and no longer exits 1 on a failed moment. Add `--score-yield` for the old behaviour.
- The GitHub Action counts every pinned recording in the talk-over and P95 reply limits. It used to leave out the known-failing ones, so these numbers move and a job can change from pass to fail, or back.
- The GitHub Action runs `contract verify` when you give it a transcript, so the contract's own checks can now fail the job.
- A replayed `cmd:` agent that crashes, hangs or prints extra bytes on stdout fails the replay.
- `hotato pin` accepts only a barge-in or a talk-over. With `--onset`, the time must be within 0.02 s of where one starts.
- `hotato pin` refuses a call where the caller talks far more than the agent, because the channels may be swapped. Run `hotato check` again with `--caller-channel left` or `right` to confirm them, then pin.
- JSON: `command` can be null in `check --rank`, `hotato-output/autopsy-apx-<id>.json` drops `source`, `source_path` and `report_path` (local paths are kept in `hotato-output/local/`), and the MCP `check` tool returns an empty `report_path`.
- The contracts suite name in JUnit files and the badge text changed: a pass on a stored clip now says the agent was not run.

The details are below.

### Added

- The README says to record the caller and agent on separate channels before its first own-recording command.
- `hotato prove --replay-agent` on one pinned call prints when the agent yielded and how long it talked over the caller, and says why a replay could not be scored. `proof.json` carries the same as `measurement` or `replay_issue`.
- The listening report prints the exact `hotato pin` command for each moment that can be pinned, and names the caller and agent channels beside the timeline with the flag that swaps them.
- The package lists Python 3.14, which the full test lane already covers.
- `hotato connect --setup cartesia` prints a recording scaffold for Cartesia: every agent call is already saved with a recording (unless zero data retention is on), hotato reads it as mono (scored only behind `--allow-mono`), and the `hotato scan --from cartesia --allow-mono` command (#298, thanks @kanalia7355).
- `spec/incident_actions_vectors.json` holds shared test vectors for the rule, so a second implementation can be checked against the same cases.
- `spec/swap_check_vectors.json` holds golden cases (including the 1.0 s, 1.5 times and two-turn edges and missing first speech) for the channel-swap check. These cases are also available for browser parity checks.
- `check` and `pin` accept `--aligned` with `--caller`/`--agent` (`aligned=True` in Python). This attests a common start, required when lengths differ by more than 0.5 s. Direct pair scores include `pair_alignment`. The same guard applies to mono pairs in `prove` and Deepgram ingest.
- `hotato check` and `hotato check --trust-only` warn when the two channels are almost the same signal (a mono call copied to both, then re-encoded or given a different gain). Exactly equal channels were already refused; this only warns.
- `channel_mapping.source` may be `browser-toggle`, and `swap_check` may carry `suspected_under_default`, in reports made on the hotato.dev/try page. See `docs/CHANNELS.md`.
- `hotato check call.wav --handoff [PATH]` writes `handoff-apx-<id>.html` and `.json` (schema `hotato.handoff.v1`): the file to send to engineering. It never holds audio, the file name, a local path or a transcript, and it scans its own output and deletes it (exit 2) on any sign of audio. It holds a recording fingerprint and the call id when known; `--no-call-id` drops the call id. The retest command appears only for barge-in and talk-over incidents. The exit code comes from `--fail-on` only.
- `--include-audio` writes a report that contains audio: the file name says `contains-audio`, with a red banner and `<meta name="hotato-contains-audio">`. `--embed-audio` is a deprecated alias and prints a warning.
- `--score-yield` keeps the older scored-moment report for `check WAV --out`.
- MCP `check` takes `handoff` and `include_audio`; the default now writes the audio-free handoff. `no_call_id` omits `source_call_id`'s value. Folder checks return counts and calls without paths, filenames or raw refusal text.

### Changed

- A listening report that holds call audio opens with a warning not to share the file, and names `--handoff` for a summary without audio.
- Docs, generated starter files and the pinning skill say a contract contains call audio, and stage one named contract instead of all of `contracts/`.
- `hotato connect --help` names every `--setup` stack, read from the same list the command accepts (#297, thanks @haseemajaz).
- JSON: `check --rank` keeps the original rank and ref in `next[]`, but `command` is now nullable. A refused row has `command: null`, `not_pinnable` and empty `eligible_actions`. `candidates[]` in rank state, analyze and demo reports and `scan.unlisted[]` also carry `eligible_actions`. Overlaps can carry `echo_covered` or `verdict_eligible`; folder calls list `pin_refs`. Analyze config records channel indices. Single-recording CLI scans add `folder_path` (the local absolute directory). Monitor and cloud incidents can carry `verdict_eligible` and `two_channel`.
- Candidate promotion verifies kind and time against the source. A stereo or paired-track onset must match an overlap within 0.02 seconds. Fixture provenance names `hotato pin` or `hotato pin --promote`.
- One shared rule for which moments can become a yield/hold test: only a barge-in or a talk-over. Dead air, a slow reply and a suspected echo are refused, with the same message in `hotato pin` (by id, by `--promote` ref, by `--onset`) and the MCP tools, and the refusal names the rows that can be pinned. A refused pin writes no file.
- `hotato check --rank` and `hotato scan` show no pin command for a row that cannot be pinned; they print `not pinnable: <why>` instead. Check and scan JSON carry an `eligible_actions` field per row.
- The scan demo page shows pin commands only on rows that can be pinned, using the current `hotato pin --promote` command, and writes the JSON file the commands name beside the page.
- Removed retired command names (`start`, `analyze`, `fixture promote`, `investigate`) from output text, the failure-record demo line and the docs.
- `hotato check` and `hotato scan --stereo` read the channel-swap check through one function (`channels.assess_mapping`).
- Short mono gaps are labeled SILENCE, not LATENCY SPIKE. Mono findings no longer carry the "dead-air-after-caller" failure-pattern link: one mixed channel cannot say who stopped.
- `contract verify` JSON adds `evidence_mode` (replay, frozen, none). Proof JSON still uses the contracts lane's `mode`. Machine verdicts and exit codes are unchanged. Frozen successes display as RE-SCORED.
- A replay with no recording due to replay errors reports `none` in verify and proof. Badge JSON also distinguishes mock suites and unsuccessful replay attempts. Verify notification `text` includes evidence; `describe` help strings reflect the new wording.
- JUnit: contract create, contract verify and prove now qualify the contracts `testsuite` name by evidence and add the `hotato.evidence` property. Testcase IDs are unchanged.
- Badge endpoint JSON changes `label`, `message` and `color` for frozen and empty results. Incident JSON keeps `kind` but updates `fix` strings `why` and `text`. `pin` text and unsigned label output are shorter; `prove` omits the text content ID.
- Every result now carries one evidence mode: replay, frozen or none. A pass from a stored clip says the agent was not run in prove, contract verify, the PR comment, the job summary, JUnit and the README badge. The badge reads "stored clip | hotato N/M re-scored" in grey for a stored-clip pass, "voice tested" in green only after a replay, and "no contracts" when nothing is pinned.
- The starter CI step is named "Re-score pinned clips (stored evidence; does not run your agent)", prints a notice when no contracts are pinned, and ships a commented replay step.
- `check`, `scan` and `pin` use plain incident names ("Did not stop when interrupted", "Started before the caller finished"), say "first setting to check", and hedge the cause. The default channel-mapping line only prints when the swap check is suspected or with `--verbose`. The pin output drops the `next:` block.
- Tagline: names the setting to check, and replays the caller against your agent in CI.
- `check --handoff --format json` adds `schema`, `audio_included`, `json_path`, fingerprints and the handoff fields to the v1 required keys; `incidents[].t_sec`/`fix` mirror `start_sec`/`platform_fix`. CLI `report_path` identifies the actual destination. MCP `check` keeps v1 but withholds paths (`report_path` is empty; no `source`, `source_path`, `envelope_path`, `json_path` or file links), omits raw arguments from `command` and replaces raw errors with safe diagnostics.
- Persisted `autopsy-<id>.json` drops `source`, `report_path`, `envelope_path`, `trace.source_format` and incident `trace_evidence`; `source_path` moves to `local/autopsy-<id>.json`. `pin` can still read older inline paths. Folder summaries omit `directory_path`, use ids for `directory`, `calls[].source` and swap filenames, relative report names and generic `refused` entries.
- Audio-free `--out` omits raw trace and live settings. Scored copies and CSV exports use `recording` for the single event id and title label and blank the provenance side `path`. The demo battery's `--out` copy also omits audio unless requested.
- **Default report moves.** `hotato check call.wav` writes the listening view (with audio) to `hotato-output/local/listen-apx-<id>.html` with a "contains audio, not for sharing" banner. `hotato-output/autopsy-apx-<id>.html` is no longer written; `autopsy-apx-<id>.json` (used by `pin`) stays.
- `check WAV --out PATH` no longer silently switches to the scored-moment yield report and its exit 1; it writes the same whole-call report as `check WAV` (no audio unless `--include-audio`). Use `--score-yield` (or `--onset`/`--expect`) for the old behaviour.
- Library `run_autopsy(embed_audio=...)` now defaults to `False`.
- `hotato check --demo --all` listening report and the starter `contracts/README.md` say they contain audio.

### Fixed

- `--caller-channel` now confirms the channels: a call that looked swapped can then be pinned and gives a verdict. Before, naming the channel changed nothing.
- `hotato check` and `hotato scan` no longer hear steady line noise (street, fan, hiss) below about -27 dBFS as nonstop speech, which reported talk-over on calls that had none. Speech less than about 6 dB above that noise is not counted.
- The talk-over tile reads "Talk-over: agent cut in", matching the explanation under it.
- A report's fix drawer says "First setting to check" once, then gives each platform's setting on its own line and keeps any "only if" condition.
- A report with no audio clip no longer says it contains a recording, even with `--include-audio` or a file name that looks like a media header.
- A replayed `cmd:` agent that crashes, hangs or prints extra bytes on stdout after its last frame now fails the replay; it used to pass. Agents must exit zero when stdin closes and log to stderr.
- A mono recording no longer reads as cleared for talk-over: the brief line says mono measures silence only and how to export separate channels, and `--trust-only --diarize` is described as a separation check, not a talk-over score.
- The report's next step for a pinnable moment is `hotato pin`, before any replay; it no longer suggests replay for moments that cannot be pinned.
- An unknown `--platform` says to omit the flag to check the recording anyway, instead of suggesting a different platform.
- The GitHub Action no longer passes `HOTATO_APP_TOKEN` to the `hotato` replay it runs, and it escapes the values in its `::error` and `::warning` lines, so a message with a newline, `%`, `:` or `,` prints as one intact annotation.
- `hotato report` shows `n/a` for a timing that is not a number instead of stopping with an error.
- The GitHub Action counts known-failing recordings in the project limits (a breach on one of those used to pass), keeps the transcript by running `contract verify` when one is given, and still posts its pull request comment after a failed gate, so a stale passing comment is replaced.
- `check WAV --no-audio --out FILE` exited 2 ("unrecognized arguments"); `--no-audio` is accepted wherever `--out` is.
- README, SECURITY.md and docs no longer tell people to share with `--no-audio`.

## [2.9.1](https://github.com/attenlabs/hotato/compare/v2.8.0...v2.9.1) (2026-12-19)

The first published 2.9 version: 2.9.0 was tagged but never released.

**Read this before you update.** Four changes can turn a passing job or a working server into a refusal:

- Self-hosted cloud app behind a TLS proxy: set `HOTATO_CLOUD_PUBLIC_URL` or `HOTATO_CLOUD_TRUST_PROXY=true` first, or every form answers 403.
- `contract verify` exits 2, not 1, when a contract refuses inconclusive checks and one is inconclusive. With `--replay`, checks of tool calls and state are now inconclusive, because the old trace is not evidence for the new audio.
- Damaged or out-of-range recordings that used to be read are refused.
- The MCP server accepts only listed flags, and runs commands and metric plugins only from `HOTATO_MCP_COMMANDS`.

The details are below.

### Added

- `python -m hotato.benchmark` can publish and verify offline timing runs, sweep synthetic difficulty and score imported events.
- `simulate`, `mock calls --scenario` and contract verification report measured tool calls and final mock state. `mock calls --scenario FILE` replays a call log into the mock backend and checks the result. A check that read no evidence says `not measured`, and a contract whose checks all lack evidence is marked `INCONCLUSIVE`, not `PASS`.
- `hotato judge accuracy` and MCP `judge` action `accuracy` measure word and character error rates offline against reference text, show aligned edits and optionally fail above a limit. Comparisons over 150,000 by 150,000 characters are refused.

### Security

- **Self-hosted cloud app behind a TLS proxy: set `HOTATO_CLOUD_PUBLIC_URL` or `HOTATO_CLOUD_TRUST_PROXY=true` before you update.** Form posts now check the scheme and port of the browser's `Origin` as well as the host, and refuse `null`. Without either setting, sign-in and every other form answer 403. See `docs/SELF-HOST.md`.
- A changed workspace role signs that member out; they sign in again. Changing a password, turning two-step sign-in on or off and joining a workspace replace the session cookie and end the user's other sessions.
- A sign-in link or invite can be used once, also when two requests arrive together.

### Changed

- Hotato now refuses truncated or inconsistent WAV/RF64 files, non-finite samples, rates outside 100 to 192,000 Hz, more than 32 channels, more than 1,024 chunks, more than 16 MiB of metadata and recordings over the [conversion limits](docs/GETTING-STARTED.md#recording-formats-and-limits). Streamed WAV headers and unfamiliar recorder tags are supported.
- LiveKit integration: with PyAV installed, it reads only two-channel Ogg recordings (and WAV). It used to try any container, and mixed recordings with more than two channels down to two.
- `contract verify --replay` no longer scores new audio against a previous call's tool trace, so those `tool_call` and `state` checks are now `INCONCLUSIVE`. A replay that failed on such a check (exit 1) can now exit 0. To stop CI on missing evidence, set `inconclusive_policy` in the contract's `assertions` block to `refuse` (exit 2) or `fail` (exit 1).
- `contract verify` now exits 2, not 1, when a contract sets `inconclusive_policy: refuse` and a check is inconclusive.
- A malformed `tool_call` check (negative count, empty name, invalid pattern) is now refused with exit 2 before scoring.
- MCP server docs now say that a `hotato_metrics/` folder in the working directory loads without being listed.
- MCP server (`hotato-mcp`): `extra_args` accepts only the reviewed flags listed in each tool's schema (`--caller-channel`, `--agent-channel`, `--expect`, `--onset`, `--max-time-to-yield`, `--max-talk-over`, `--no-store`, `--no-open`, `--no-agents-md`, `--no-cache`). Use the CLI for any other flag.
- MCP server: a `cmd:` agent or proposer runs only when it matches an entry in the operator's `HOTATO_MCP_COMMANDS` JSON array.
- MCP server: a `metrics` plugin on the `judge` tool runs Python, so it now needs a `metrics:PATH` entry in `HOTATO_MCP_COMMANDS` and must be inside the working directory.
- MCP server: choosing environment variables for load-test headers now needs the CLI.
- MCP server: a `*.localhost` address now counts as another machine, so it needs `HOTATO_MCP_ALLOW_REMOTE_TARGET=1`. `localhost` and loopback addresses work as before.
- Self-hosted cloud can limit requests per address or token (`HOTATO_CLOUD_RATE_LIMIT_PER_MIN`, still off by default). Forms and webhooks share the streaming body limit. See `docs/SELF-HOST.md` before turning the limit on behind a reverse proxy.
- Bound call searches, dashboards, repeat expansion, exports, recording conversion, saved scenarios, manual runs, webhook admissions and token/invitation creation. A calls CSV over the limit now returns HTTP 413 instead of a truncated download.
- Large ZIP, CSV, audit and personal downloads spill to disk. Recording uploads share a conversion timeout across files and no longer wait for a busy project monitor.
- Load-test plans and results leave out an unset `from`, `agent_id`, `phone_number_id`, `twiml_url` or `callback_url` under `call`, as `telephony-call.v1` requires. They used to be `null`: read them with a default. Plan digests do not change.
- Voice traces made by a scripted simulation or read from OpenTelemetry into memory carry the required `created_at`. A scripted trace uses a fixed time, so its bytes stay repeatable.
- The load and `init` schemas now list `telnyx` and `init-auto`, which hotato already wrote.

### Fixed

- MCP server: tool arguments are bounded. Paths stay under the working directory (no `..`, home expansion, symlinks or special files), counts and durations have ranges, network targets stay local unless the operator allows remote ones, known secret values are masked in results, and stdio frames, batches and replies are size-limited, with the server answering the next request after a bad frame. See `docs/API.md`.
- `hotato check` on an empty or very short file now says the file is empty or too short to be a WAV. It used to print an empty `()` where the reason belongs.
- GitHub Action: `app-url`, `project` and `token` work again, as the web app's CI page says. They fetch the project's pinned test set, run it and report it under Tests; with `replay-agent`, a fixed moment turns green there.
- Replay gives a `cmd:` agent 60 seconds for its first answer, which includes starting up. An agent that needed over 10 seconds to load was reported as failed. `--replay-timeout` still sets the limit for every answer.
- `hotato check` no longer prints a `pin:` line for a call with no incidents, since `hotato pin` refuses it.
- `examples/verify-policy/README.md` no longer shows `hotato prove --policy`, a flag that does not exist; it shows the Python call that applies the policy. `docs/INTEGRATIONS.md` no longer lists `HOTATO_DRIVE_TO_NUMBER`, `HOTATO_DRIVE_FROM_NUMBER` and `TELNYX_CONNECTION_ID` as environment variables: `hotato.drive` takes them as arguments and reads only `HOTATO_DRIVE_OPT_IN`.
- The cloud app serves a favicon, so browsers no longer log a 404 for `/favicon.ico`.
- The empty Calls page links to Upload recordings for people without a voice platform.
- On a phone, the call page waveform and timeline keep a readable size and scroll sideways inside their card, and Settings no longer scrolls the whole page sideways.
- The cloud sign-in page says what to do after a forgotten password: use the emailed link, or ask whoever runs the server for `hotato cloud admin reset-user EMAIL --set-password`.
- `hotato scan --from` again pulls and scores calls from Ultravox, Vocode, Daily, Plivo, Genesys, Amazon Connect, Dialogflow CX and Kore. Use `--allow-mono` for the mixed recordings; Amazon Connect uses two channels.
- `hotato pin --promote candidates.json#1` now accepts the JSON written by `hotato scan --stereo call.wav --format json --out candidates.json`. It uses the scan's recording, channel order and candidate onset.
- A missing suite recording or refused mono separation now selects
  `schema_version: "2"` for the run. Validate with `envelope.v2.json`:
  unmeasured verdict readings are required nulls, not a hold or zero
  talk-over. The frozen v1 schema and previously valid scores are unchanged.
  Strict v1-only readers still reject these runs. See [the API](docs/API.md#the-envelope).
- Reports, timing assertions and exports distinguish unjudged inputs from
  measured failures. Incomplete CSV exports append `scorable`. Refused events
  do not enter pooled timing statistics or produce a pass rate by themselves.
- The public contact address is now contact@hotato.dev (security reports, conduct reports, access requests).

## [2.8.0](https://github.com/attenlabs/hotato/compare/v2.7.0...v2.8.0) (2026-12-17)

**Read this before you update a CI job.** A recording that cannot be judged, because both channels carry the same signal, the caller is silent or nothing can be measured, could pass in some commands and was refused in others. These commands now agree. A build that was green only because of such a recording turns red, and the output names the recording.

| Command | Recording | Exit code or result in 2.7.0 | Now |
|---|---|---|---|
| `check FILE --out report.html`, with or without `--onset` | The input check finds that one channel copies the other | 0 | 2 |
| `check FILE --fail-on critical` | The input check finds that one channel copies the other, beyond identical channels, which were refused before | 0 | 2 |
| `check FOLDER --fail-on critical` | One such recording among good ones | 0 | 2 |
| `check FOLDER --fail-on critical` | One such recording beside one with a critical fault | 1 | 2 |
| `check FILE --onset SEC --expect hold` | Caller silent | 0 | 2 |
| `check FILE --onset SEC --expect yield` | Caller silent | 1 | 2 |
| `sdk.run_suite` with your own audio, `.passed` | One recording missing, silent or too short in a hold scenario | `True` | `False` |
| pytest with `--hotato-suite` | One recording missing, silent or too short in a hold scenario | 0 | 1 |
| pytest with the `hotato_score` fixture | Channels identical | 0 | 1 |
| `prove --contracts`, `contract verify` | An incomplete `*.hotato` folder beside good ones | 0 | 2 |
| `check FILE --fail-on critical` together with `--out` | Any that can be judged | 2, not supported | 0 or 1 |

The input check recognises identical, nearly identical and inverted channels and most quieter, delayed copies. A delayed copy at the same level can still be scored, as in 2.7.0.

In a set, a measured failure still gives 1, also when another recording could not be judged. In a folder, a refused recording gives 2 whatever the others show, as in 2.7.0. `--no-fail` exits 0 wherever it did before. The functions `run_single` and `run_suite` and the JSON documents are unchanged.

**If a job keeps the JSON and decides by its `exit_code` field, also look at `summary.not_scorable`.** The field says whether a check failed, not whether everything could be judged, so it can be 0 for a recording that nobody could judge. That was so in 2.7.0 too. `docs/CI.md` has the one line that checks both.

### Added
- `--fail-on` works together with `--out`, `--format csv` and `--platform`.
- `--no-fail` names on stderr every recording that could not be judged.
- A result of `hotato.sdk` has `process_exit_code`: 0 passed, 1 a measured failure, 2 something could not be judged.
- `docs/SELF-HOST.md` explains how to back up the self-hosted app, restore it, test a backup and go back a version.
- The self-hosted app's packages are pinned in `constraints/cloud.txt` and audited in CI. Its tests run on PostgreSQL in CI too, and the test suite runs on Python 3.14.

### Changed
- When `check FILE --out` exits 1 without `--onset`, `--expect` or `--fail-on`, one line on stderr says which rule failed and how to state your own.
- A scenario that tests the agent's own echo says so with `reference_render.caller_is_echo_of_agent` and `expected.yield` set to false. Without both, such a recording is refused as a copied channel. `check` with `--fail-on critical` on the bundled `07-echo-bleed` recording now exits 2, because its channels are too alike to judge without that statement.
- `docs/VERSIONING.md` says that the removals in 2.0.0 broke the 90 days' notice. CI now checks every removal against that rule.
- Commands that 2.0.0 removed no longer suggest staying on 1.x, which gets no fixes.

### Fixed
- The pull request comment no longer lists a recording that could not be judged as a failure or a regression.
- `check FILE --out report.md` writes Markdown. It wrote an HTML page under that name.
- A `contract.json` with a field of the wrong type ends with exit code 2 and a message that names the field. Some of these files passed before, others ended in a Python traceback.
- **Self-hosted app: a recording whose deletion failed could stay on the disk.** The app forgot such a file after the first try. It now remembers the deletion together with the change that caused it and tries again until the file is gone.
- Self-hosted app: a missing recording can no longer become a baseline.
- Self-hosted app: every report mail ends as sent or failed, and one that cannot be sent no longer holds up later ones. Reports in UTC work on a machine without time zone data.
- `docs/SDK.md` installs the TypeScript client from a checkout. It is not on npm; do not install a package of that name from there.

## [2.7.0](https://github.com/attenlabs/hotato/compare/v2.6.1...v2.7.0) (2026-12-17)

### Added
- The self-hosted app has SAML 2.0 single sign-on beside OpenID Connect, with the new extra `hotato[saml]`. An owner sets it up on the Security page and has to pass a test sign-on before it can be turned on or required. `docs/SELF-HOST.md` describes the checks and their limits.
- The self-hosted app has dashboards you build yourself: a figure over time, one figure with its change since the period before, a table by agent, or how many calls had a fault. Every point opens the calls behind it. A figure that no call measured reads "not measured".
- A run of the test set or of saved scenarios can repeat every test up to 10 times and shows how often each test passed. Two runs can be compared: what got worse, what got better and which figures changed. Tests can be put in named groups, and a run can cover one group.
- The Scenarios page imports the files that `hotato import` writes. A test and its caller script become one saved scenario. A line nobody wrote yet stays as a visible blank, and the scenario does not run until it is filled in.
- In a saved scenario, a line that starts with `says:` checks the agent's words under the expected outcome or under must not, also in languages written without spaces, such as Chinese, Japanese and Thai. A call without agent replies, or one that was cut short, is shown as not judged.

### Changed
- A phrase rule that names a role now also covers the other common names for it (`agent`, `assistant`, `bot`, `ai`). When the transcript has no readable reply from that role, the result is INCONCLUSIVE. A phrase that had to be absent used to pass there.
- An `order` rule compares the end of the first phrase with the start of the second when a phrase is split over replies. A missing reply after both phrases no longer matters.
- A test call to a WebSocket text target waits 1.5 seconds after each reply for further messages, and 3 seconds at the end of the call. The reply time shown still ends at the first message.

### Fixed
- **Forbidden phrases could pass.** Before 2.7.0, a rule that a phrase must be absent could pass although the agent said it, in three cases: the reply was written with a curly apostrophe, an unusual hyphen or an invisible character; the words were split over two or more replies in a row; or the target sent the words in a second message of the same reply. The rule packs we ship were affected too. All three are now found. A phrase does not run on over the end of a sentence or another speaker, and a rule with an open-ended wildcard such as `.*` is checked within one reply, as before. So is a phrase in a language written without spaces, such as Chinese, Japanese or Thai: the replies are read with a space between them. What 2.6.0 finds in a reply is still found. For a phrase split over replies, the result names them. Run your rules again on calls that passed.
- **Security, self-hosted app: a workspace kept a say over accounts on an email domain it no longer had.** Before 2.7.0, when a verified domain moved from one workspace to another on the same server, the first workspace's single sign-on or directory (SCIM) could still open an account it had linked before, with that person's access to other workspaces. Removing a domain now ends its sessions and links, and the old workspace can't open, rename or activate such an account any more. A server with one workspace was not affected.
- **A tool receipt could prove the wrong call.** Before 2.7.0, a `tool_result` rule ignored `args_subset`, so a refund receipt for order A cleared order B. It also passed on a call that recorded an error, and it took `1` for `true`. Now `args_subset` ties the result to the call with those arguments, a call that recorded an error never passes, and values must match exactly (`40` and `40.0` are the same number). Run your `tool_result` rules again on calls that passed.
- **A failed tool call could look successful in an imported OpenTelemetry trace.** The import dropped the status of a span, so a rule that a tool must not have errored passed on a call that had failed. The status, `error.type` and exception events are now kept, also when a trace is exported and imported again.
- A field that a rule does not read, such as `args` for `args_subset`, used to be ignored, so the rule could pass without the check. It now ends with exit code 2 and names the field, the rule and a similar known field, if there is one. A note in `description`, `note`, `notes` or `comment` is still fine; move notes in other fields into one of these.
- When a trace does not record, hides or contradicts the arguments or the result that a `tool_result` or `tool_call` rule needs, the result is INCONCLUSIVE. Some of these calls passed before and some failed. An INCONCLUSIVE result does not fail a build unless the rule file says so: set `"inconclusive_policy": "fail"`.
- Tool arguments and results recorded as JSON text are now read. Such arguments used to stop a `tool_call` rule with a Python traceback.
- Private details that are split over two replies of the agent in a row, such as a card number, are found and removed from both.
- When replies of a test call may be missing, a forbidden rule reads "unknown". It does not pass.
- A talk-over that was sent to the app without its length showed 0.00 seconds. It now reads "not measured".
- A `--since` value that is far too long ends with the usual message and exit code 2. It used to stop with a Python traceback.
- More checks that could pass wrongly now fail or read "unknown": a forbidden phrase spread over several replies or hidden by invisible characters, a count with a maximum above zero, a card number split over replies, policy rules, agent roles written another way (such as "assistant"), `says:` lines, live calls with missing turns, repeated runs and their comparison, and JSON with a field given twice. An empty reply still counts as saying nothing.
- After a person deletes their account, the audit log of the self-hosted app no longer keeps their email address in the entry for that request.
- A `tool_result` rule no longer passes on a receipt that says it failed in other words, such as `"status": "failure"` or `"not_found"`. An outcome that the rule did not ask about, such as `cancelled`, `declined`, `pending` or `claim_denied`, is the right answer of some tools and a failure of others, so the result is INCONCLUSIVE; add the status to the rule to decide it. The rows of a list, such as a customer's orders, are read as data, unless a row records an error, as `"success": false` does. A code or message that stands for no error, such as `"0000"` or `"none"`, is no error.
- A forbidden phrase is now also found when the words are apart by two spaces or a wide space, when an unusual invisible character stands inside a word, when the letters are full-width, and when an accent or a joined pair of letters is stored another way. A hyphen and a space stay different: write `no[- ]cost` for both.
- A reply whose text is missing from the transcript (no `text`, or null) is unknown, and the result is INCONCLUSIVE unless the other replies decide it. It used to be read as a silent reply, so a forbidden rule could pass.
- A phrase that has to be said may run over neighbouring replies of the agent too. If the text between them is missing, the result is INCONCLUSIVE. The `phrase` of an `outcome` rule also knows the other names for the agent.
- A small YAML file that would grow into a huge one, through aliases of aliases or a long `%TAG` prefix, is refused before it is read. Where PyYAML is installed, importing such a file as a scenario could use up the server's memory. Ordinary aliases still work.
- In the self-hosted app, the Tests list counts only judged calls, as the run page does, and shows no percentage when nothing was judged. A run of saved scenarios is no longer shown as "no cases". Two grid lines of a chart no longer carry the same label. Comparing two CI runs shows a known failure that was fixed as better, and a check that could not be verified as not scored.
- When two runs are compared, a test that is certain to pass less often is listed under what got worse, also when some of its repeats were not scored.
- For Pipecat, the suggestion to change `user_speech_timeout` now says that it applies only to a bot that uses `SpeechTimeoutUserTurnStopStrategy`. Pipecat's default turn detector has no such setting.

## [2.6.1](https://github.com/attenlabs/hotato/compare/v2.6.0...v2.6.1) (2026-12-17)

This release fixes sign-in faults in the self-hosted web app (`hotato cloud serve`). The command line is not affected. If you run the web app, update, then read "After the update" below.

### Security
- **An account opened on another person's address kept its access.** In 1.25.0 to 1.27.0 and 2.1.0 to 2.6.0, signing up with a password did not prove who owns the address. With open sign-up on (it is off by default), or with any invitation link, an outsider could open an account on a colleague's address. When the colleague arrived by single sign-on, SCIM, or an emailed link and an invitation, that account joined the workspace, and the outsider's password and sessions still worked. Now, when single sign-on or SCIM first brings an account whose address was never proved into a workspace, it loses its password, second factor, sessions, linked sign-ons, API tokens and unused invitations. The first emailed link does the same for an account without a second factor; the person is told and can set a new password. An account with a second factor is still asked for it and loses nothing.
- **API tokens outlived the person who made them.** In 1.22.0 to 1.27.0 and 2.1.0 to 2.6.0, a person's API tokens kept working after they were removed, demoted from owner, deactivated through SCIM or deleted. They are now revoked at that moment. Make a new token first for a job that still needs one. This includes the token behind a provider webhook that the person registered: register the webhook again, or its calls stop arriving. SCIM tokens are not revoked, because that would stop the directory from removing people; the Security page marks one whose maker is no longer an owner.
- **Sessions outlived single sign-on.** In 1.25.0 to 1.27.0 and 2.1.0 to 2.6.0, when an owner turned single sign-on off without a re-check interval, removed it, or moved it to another provider, the people it had signed in stayed signed in until their session ran out. Those sessions now end at once, the owner's own included. After a move to another provider, single sign-on is off until a test sign-in passes.
- An invitation names one email address, is accepted only with that address, and can be used once even by two requests at the same moment. Whoever holds the link can open the account, so send it only to that mailbox.
- **A former owner could come back.** An owner who was removed, demoted, deactivated or deleted could still use an invitation they had made earlier, or a second one that another owner had sent them, and become an owner again. The unused invitations that they made or that name their address are now deleted at that moment, also when the directory changes the address. An owner who was being demoted could also undo it by asking for the owner role again and again, for themselves or for a directory group they are in; that is refused now.
- **A person the directory had switched off could come back.** Someone who signed in through single sign-on at the same moment as SCIM switched them off could stay a member, and a second "off" from the directory did nothing. The two now happen one after the other, and a second "off" removes a member who is still there.
- On PostgreSQL, a SCIM change that was refused while another one for the same person was waiting could stop the whole server until a restart. It no longer does.
- Two owners who removed each other, or deleted their own accounts, at the same moment could leave a workspace without an owner. One of them now stays.
- When the server is busy with another change to the same workspace, a request that has waited 15 seconds for it (on PostgreSQL up to about 30 when several wait) is answered with status 503 and "Try again".
- An email address with an invisible character before the @, or one that turns into a plain letter (such as a full-width letter), is refused at single sign-on, in SCIM user names, at sign-up, on invitations and by `create-user`. Some of these were read as the plain address, which may be another person's.

### Changed
- When open sign-up is on and the server can send email, a new account proves its address with an emailed link. `HOTATO_CLOUD_VERIFY_EMAIL=false` keeps the password form. The server logs a warning when open sign-up runs without that proof.

### Added
- `hotato cloud admin check-accounts` lists accounts and tokens to look at and changes none of them. `hotato cloud admin reset-user EMAIL` takes every way in off one account.

### After the update
- Updating does not remove an outsider who is already in. Run `hotato cloud admin check-accounts` with the server's `DATABASE_URL`, and `reset-user` for an account that is not its owner's. The command cannot see who is behind an account that joined by invitation, so also read the list of members of each workspace.
- Revoke the API tokens that `check-accounts` lists, such as those of people who left before the update.
- The first emailed link into an account with a password and no second factor also revokes the API tokens made with that account, an honest owner's included. Make a new token for a job that stops.
- Send open invitations again: those made before this version no longer work.
- Replace API tokens made before 1.25.0: they have no recorded maker.

## [2.6.0](https://github.com/attenlabs/hotato/compare/v2.5.0...v2.6.0) (2026-12-16)

### Added
- The self-hosted app has an issues page. A fault that keeps coming back on an agent is one issue, with its first and last time seen, a state you set (open, acknowledged or resolved) and a note. A resolved issue opens again when the fault shows up in a newer call.
- The self-hosted app can send a scheduled report, daily or weekly, by email or to Slack: how many calls came in, the main faults, what changed since the period before, and links to the calls behind each number. The worker (`python -m hotato.cloud worker`) sends it on time, so the worker must be running; "Send now" works without it.
- When you connect a platform, you choose how far back the first import goes (7, 30 or 90 days, a date, or skip it) and which agents it takes. An import that matches no calls says so and lets you choose again, and choosing an earlier range later brings in the older calls without duplicates. A first import takes up to 200 calls.
- The alert rule form covers more: a metric over a window of calls, a trend away from normal, a fault at a given severity, the agents a rule applies to and where it is sent, with a plain sentence that shows what the rule means before you save it. The sentence also says how many calls the rule waits for, and a rule can be limited to the agents you choose.
- The calls page can download the filtered calls as a CSV, tag calls, send them to review, and filter by the value of a metric.

### Changed
- A fault is counted out of the calls where it could be measured, on the issues page and in reports: talk-over and missed interruption need a two-channel call; a slow reply and a long silence need only a recording that could be read. Each count reads "N of M calls where this can be measured", and the calls that could not be measured are shown apart, never as clean or as 0.
- Lists in the app show an agent by its name from the platform, and by its id when the name is not known. The voice stability score is no longer shown on the pages.
- A rule's sentence names the fault in plain words, for example "Alert when a missed interruption is found at critical or worse on a call."

### Fixed
- `hotato contract create` and `hotato pin` given only `--caller` or only `--agent` says which recording is missing and exits 2. It used to stop with a Python traceback.
- The OpenTelemetry export tests no longer fail when the shell sets `OTEL_SDK_DISABLED=true`: they clear the `OTEL_*` variables first. Thanks to @PraveenReddy-06 for reporting the four failures.
- The nightly truth check lists a site command that stops on a missing vendor key (`hotato import vapi --api`) as "needs a key" instead of failing on it. Any other failure still fails.

### Security
- Webhook deliveries no longer follow redirects. In 2.5.0 and earlier an alert sent to a webhook address followed a redirect to wherever it pointed. A webhook that answers with a redirect now fails with a clear message, and the message is not sent on.
- When the server is set not to reach private networks, an alert or report is sent only to the address that was checked. In 2.5.0 and earlier, a name that changed its address between the check and the sending could still reach a private machine.
- "Require SSO" in the self-hosted app now holds for every way to sign in. In 1.25.0 to 1.27.0 and 2.1.0 to 2.5.0 the check read the form apart from the page that handled it and could miss the address, and it did not cover an emailed link or a second factor already under way. A person on a required domain could then sign in, sign up or accept an invitation without single sign-on. The app now decides when it opens the session, so every other way is refused and the person is sent to single sign-on. Owners keep their password, and API tokens work as before.
- Turning on "Require SSO" now ends the open sessions of people on those domains who signed in another way. In the same versions those sessions went on until they expired.
- What to do if your workspace requires single sign-on: update. Then look in the workspace's audit log for `auth.sign_in` entries whose method is not `sso`, from people on your domains who are not owners, dated after you turned the rule on. Check any API tokens and invitations those people made.
- A person deactivated through SCIM is no longer let back in by single sign-on. In 1.25.0 to 1.27.0 and 2.1.0 to 2.5.0, if your identity provider still signed them in and "Open an account on first sign-in" was on, they were added to the workspace again. They are now refused until your provider activates them, whichever way your provider spells the domain of their address (a final dot, capitals or full-width letters). If you use SCIM: update, then look in the audit log for an `auth.sign_in` entry with method `sso` that comes after the `scim.user_updated` or `scim.user_replaced` entry that deactivated the same person, and remove that person in Settings.
- The audit log now names the account a failed password sign-in was for, and the person who made a change, from the same values the app itself uses. In 1.25.0 to 1.27.0 and 2.1.0 to 2.5.0 a request made for the purpose could be logged under another name or none, and on a server with a demo workspace could be left out. A request that only led to the sign-in page is no longer logged as a change.

### Documentation
- `docs/ENVIRONMENT.md` covers the model key, the judge model, the reviewer name and the retired-command notice (#266, thanks @PraveenReddy-06).

## [2.5.0](https://github.com/attenlabs/hotato/compare/v2.4.0...v2.5.0) (2026-12-15)

### Fixed
- `hotato suite run` no longer reads as "my agent passed". Every report (text, Markdown, HTML, `suite-run.json` as `agent_tested: false`, the pull request comment) says the suite ran offline against mock agents and did not test the agent, and how many checks were scored. A test with nothing scored is `not_scored`: it is left out of `passed_tests` and of the reliability numbers.
- An imported test's expected tool calls were scored against a mock agent made of the same calls, which always passed. They are now inconclusive until you edit the mock agent in the scenario file.
- `hotato import` no longer puts a description in the caller's mouth. The caller says only the source's opening line or scripted turns; where the source only describes the caller, `say` is left empty and the output and `import-report.json` (`needs_caller_lines`) name the file and field to fill. `simulate`, `scenario validate` and `suite run` name the same field.
- `hotato import` reads more of the scripted turns that are in the source: Roark's nested `steps` and `CUSTOMER_FIRST_MESSAGE`, and Coval's `script_turns`.
- `hotato import vapi --api` reads every page of the lists that answer a bare array; it used to stop after the first 100 items. A list that may be incomplete is named in the output.
- Checks that are only an id (a Vapi `structuredOutputId`, a Cekura metric id, a Roark plan metric) are listed as not mapped, with what to do, when their definition is not in the input. `hotato import vapi --api` fetches the structured output's definition.
- `hotato import vapi` keeps every scenario that has no id; they used to overwrite each other and one was left. An item that is not an object, and two different objects under one id, are named in the output.
- The import report's "mapped" lines name only the files written for that test and the parts that hold the field. They used to list a persona file or a scenario variable that was not there, and a Vapi check's `required` flag and extraction schema, which are now listed as not mapped when they matter.
- `hotato import bluejay --api --id` takes `digital_human:` and `custom_metric:` as well as `digital-human:` and `custom-metric:`.

### Changed
- `hotato suite run` exits 2 when no check was scored, and `hotato prove` calls that suite inconclusive. Both were a pass before. This includes a suite you wrote yourself with only model-judged criteria or no checks: give a test a check that needs no judge (such as `phrase`, `tool_result` or `state`), or judge a conversation with `hotato judge run`. A suite with at least one scored check keeps its exit code. So does one whose checks all came back inconclusive under `inconclusive_policy` `fail` (1) or `report` (0), but `prove` no longer passes the second.
- The GitHub Action's summary counts tests that were not scored, and shows a run with none scored as inconclusive.
- After an import the next steps start with `hotato check` on a call recording, then `hotato simulate --chat` and `hotato judge run`.
- `hotato suite run` without `--agent` says what to pass and which commands test a running agent.

### Documentation
- `docs/IMPORT.md` says the importers are built from each vendor's published formats and have not been run against live accounts, and who Roark's file and `--api` routes are for.

## [2.4.0](https://github.com/attenlabs/hotato/compare/v2.3.1...v2.4.0) (2026-12-15)

### Changed
- `hotato check` on a mono file prints the next step for talk-over (`--trust-only --diarize`). The `pyannote` diarizer's errors name the missing step (extra, model terms and token, one-time weights download), and the quickstart in `docs/DIARIZE.md` lists the steps in order.
- `hotato improve` counts a trial as failed when the agent completed it on the best config so far and not on the proposed one. It used to leave such a trial out of the proposal's pass rate.

### Added
- `--agent vapi:<assistantId>` replays the pinned caller against an assistant hosted on Vapi over its WebSocket transport and scores the new call. Each replay is a paid Vapi call, so it needs `--replay-allow-remote` and a key, and `--replay-max-calls` (default 20) caps the calls of a whole run. Tested on a local stand-in, not run against a live account. See `docs/REPLAY.md`.
- `--noise babble,tv,wind,speakerphone_echo` on `prove --variants`, `ab` and `improve` adds a named, synthesized acoustic scene to each caller variant. The echo scene feeds the agent's own output back into the caller channel during the replay, so it needs a `cmd:`, `ws://`, `vapi:` or `elevenlabs:` target and is refused for LiveKit and Pipecat. See `docs/REPLAY.md`.
- `hotato ab` leaves out and lists a caller variant whose call to a hosted agent (`vapi:`, `elevenlabs:`) failed, instead of counting it against that agent. A local agent that dies on a variant still counts as failed.
- A real-time replay of a hosted agent is not scored when the machine running hotato falls more than 250 ms behind real time; the receipt records `max_late_ms`.
- `--agent elevenlabs:<agentId>` replays the pinned caller against an agent hosted on ElevenLabs Agents and scores the new conversation. Built from ElevenLabs' documentation and published client, and tested on a local stand-in, not run against a live account; each replay is billed by ElevenLabs and the pinned caller audio leaves the machine, so it needs `--replay-allow-remote`. `--replay-max-calls` now caps the calls of a whole run across `vapi:` and `elevenlabs:` agents. See `docs/REPLAY.md`.
- `hotato connect --setup bland` prints a recording scaffold for Bland: the Send Call `record: true` option, a note that the recording is mono (scored only behind `--allow-mono`), and the `hotato scan --from bland --allow-mono` command (#258, thanks @pkray2012).

### Documentation
- README: opens with the demo, a try-it command and an at-a-glance table (#252). An "If you need ..." table answers common questions with a command and a page for each, from mono recordings to CI for hosted agents (#259).
- 34 links to pages removed in 2.0 are fixed, and a test checks that every repo link resolves (#253).

## [2.3.1](https://github.com/attenlabs/hotato/compare/v2.3.0...v2.3.1) (2026-12-11)

### Documentation
- First-run install path: README, `docs/GETTING-STARTED.md`, `AGENTS.md` and `llms-install.md` lead with `uv tool install hotato`, check the installed version, fall back to a `uvx` PATH hint, and show the Claude Code plugin as two commands. Works on systems where `pip install` is blocked (PEP 668) (#251).
- Wording: "no audio leaves the machine" is now "scoring runs offline; hotato connects only to services you configure", since hosted diarizers and platform connectors exist. Applies to the CLI help, `docs/AUTOPSY.md` and the module docstrings.
- `llms.txt` counts the five bundled Agent Skills (it said three) and lists them.
- The PyPI package description leads with the tagline; it and the Context7 docs index name Twilio next to Vapi, Retell, LiveKit and Pipecat.

## [2.3.0](https://github.com/attenlabs/hotato/compare/v2.2.3...v2.3.0) (2026-12-11)

### Added
- `--brief` on `hotato check`, `hotato pin` and `hotato prove`: a few short lines of text output (each incident with the setting to change, the report and the pin id; the contract created and whether it passes now; the verdict and counts). Every line fits 80 columns. `--format json` is unchanged.
- `--replay-agent demo` (and `--agent demo` on `contract verify --replay`) runs the bundled stand-in agent with hotato's own interpreter, so trying the loop needs no `python` path. `demo:buggy` runs the version that keeps talking.

### Documentation
- README: a first screen with the core loop recorded from `--brief` output, CI and coding-agent setup ahead of the reference sections, and one dark look for every animation.

## [2.2.3](https://github.com/attenlabs/hotato/compare/v2.2.2...v2.2.3) (2026-12-11)

### Documentation
- docs/AUTOPSY.md, "Quick start from your platform": the heading and the `hotato scan --from` list now cover all nine stacks it pulls from (Twilio, Telnyx, ElevenLabs and Cartesia were missing), each line naming the credential variables that stack reads. Thanks to @pkray2012 (#240).

### Fixed
- The turn-taking CI job no longer fails on pull requests from forks: it skips posting its PR comment there, since a fork's token is read-only. The verdict is still in the job log (#241).

## [2.2.2](https://github.com/attenlabs/hotato/compare/v2.2.1...v2.2.2) (2026-12-10)

### Changed
- New contracts store a live replay command, so their digests differ from contracts made by 2.2.1 and earlier; old contracts still verify unchanged.
- The result envelope's `best_input` text names `hotato contract create --mono call.wav --diarize`, not the `hotato run --mono` form removed in 2.0.0.

### Added
- `hotato check --format csv|md` is declared on the check parser and listed in `check --help`. Without `--out` it exits 2 with one line (csv needs a folder, md a file) and writes nothing.
- `hotato pin --inspect` prints a `now: <live command>` line under the stored replay command for contracts that store a removed `hotato run ...` spelling; the contract file itself is unchanged, so it still verifies.
- Help and error text that named removed spellings (`hotato run --format json`, `--dump-frames`, `--scenarios`) now names live commands (`hotato run --suite barge-in --format json`, `hotato check WAV --format csv --out DIR`).

### Fixed
- `hotato check --trust-only --diarize` on a scorable mono file now names `hotato contract create --mono FILE --diarize ...` as the scoring command (with the chosen `--diarizer`), not the `hotato run --mono` form removed in 2.0.0.
- docs/CI.md "Drop it in" now hands you `ci/github_action.yml`, a workflow that installs hotato from PyPI, checks a recorded call and re-scores pinned contracts in your own repository. It used to point at hotato's own self-test workflow, which installs from hotato's source tree and needs a script only hotato's repository has.

### Documentation
- README first screen leads with the whole toolbox (check, simulate, judge, red-team, load, pin and prove), with two recorded terminal GIFs.
- docs/MIGRATE.md, "Moving from a hosted tool": one `hotato import` command per source (Bluejay, Roark, Coval, Vapi, ElevenLabs, Cekura), then the recorded-call route, with a dated, sourced comparison table.
- docs/good-first-issues.md lists starter tasks with file paths and a done-when line each; scripts/outside_activity.py counts outside stars, issues, referrers and downloads.
- Examples and CONTRIBUTING name live commands only; links to files removed in 2.0 are gone.

## [2.2.1](https://github.com/attenlabs/hotato/compare/v2.2.0...v2.2.1) (2026-12-10)

### Added
- `python -m hotato.demo_agent`: a small stand-in agent that speaks `hotato.replay.v1`, so the quickstart's replay step runs as written. `--fixed` yields to the caller (the pinned demo contract goes green); `--buggy` keeps talking (it stays red). The `hotato pin` and `hotato prove` hints print the exact command.

### Changed
- Docs and help text: scoring runs offline and hotato connects out only to services you configure (replaces "nothing leaves your machine"); mono recordings run and measure silence timing but cannot be pinned, and two-channel is explained in plain words; the hosted Vapi and Retell caveat (`prove` re-scores a recording, so a new recording is scored to show a fix); the one-line description now opens with "Open-source testing for voice agents"; `hotato judge` is named beside the no-LLM turn-timing claim; the quickstart shows the full check output and where the report and output folders land.

## [2.2.0](https://github.com/attenlabs/hotato/compare/v2.1.1...v2.2.0) (2026-12-09)

### Added
- `hotato monitor` for a team moving from another platform: `monitor run --stack` takes Ultravox, Vocode, Daily, Plivo, Genesys Cloud, Amazon Connect, Dialogflow CX and Kore.ai, and `--all` polls every platform saved with `hotato connect` into one store; the first pull scores a history window you choose (`--since 7d|30d|90d|YYYY-MM-DD|skip`, `--history-limit`, `--assistant ID`, repeatable), resumable and with no call stored twice; without `--rules` four default rules are on (talk-over rate, dead air, slow reply P95, failed-call rate) with a cooldown and auto-resolve (`--no-default-rules` turns them off); rules can be rate-based (`window.min_rate`) and P95-based (`when.stat` over `window.calls`, new metrics `reply_p50_s` and `reply_max_s`); `monitor test-alert --preview` replays the store's calls through the rules and sends nothing. The console's scheduled monitor pulls from every platform it saves a key for, can pull all of a project's connections in turn, and runs the default rules for a project with no rules of its own. See `docs/MONITOR.md`.
- `hotato import <vendor>` is back: bring a Bluejay, Roark, Coval, Vapi, ElevenLabs or Cekura test library over from its export file or, with `--api`, its read API (the key comes from the vendor's environment variable and is never printed). Each test becomes a `simulate` scenario, a conversation-test listed in `suite.json` for `suite run`, a rubrics file for `judge run`, and a persona file for `simulate --persona` where the source names an accent, language, emotion or background; vendor checks go to `assertions.json` (`judge assert`) and `rubrics.json` (`judge run`). `import-report.json` lists every field that did not map, with its value and the reason; a value that holds a credential or a webhook URL (a Slack webhook, an API key, a bearer token) is masked, because `hotato-tests/` is a folder people commit. The removal line for `import` is gone. See `docs/IMPORT.md`.
- `scripts/check_public_surfaces.py` also checks the MCP registry entry (`server.json` and its package versions), the Claude Code plugin files (`plugin.json` and the marketplace entry) and the `hotato-mcp` package against the release version offline; with `--online` it also reads the registry's latest entry, the `hotato-mcp` PyPI release, the plugin files on the default branch and the GitHub release (published and marked latest). Without `--online` it opens no connection.
- The block `hotato init` and `hotato init --agents` write into AGENTS.md (and CLAUDE.md or `.cursorrules`) carries one fixed line, `<!-- hotato:agents-block v1 -->`, right after its begin marker. A re-run leaves the file byte-identical; an older block gains the line once.
- PyPI keywords `mcp`, `claude-code`, `agent-skills` and `ai-agents` on `hotato` (and `claude-code`, `agent-skills` on `hotato-mcp`); the plugin keywords name the stacks it covers: `vapi`, `retell`, `livekit`, `pipecat`.
- `hotato cloud serve`: `HOTATO_CLOUD_PWNED_CHECK=1` also refuses a new password (sign-up, invite, password change) found in the Have I Been Pwned breach corpus, by its k-anonymity range API: only the first 5 hex characters of the password's SHA-1 leave the server, with padding. Off by default; when the service cannot be reached the password is accepted.
- A `Dockerfile` that runs `hotato-mcp` over stdio from the checkout, and `glama.json` at the repository root naming the maintainer, so Glama can build a release of the MCP server and its maintainer can claim the listing.

### Changed
- `hotato monitor run --since` defaults to `7d` (it was `1h`), and the first pull lists up to `--history-limit` calls (default 1000) instead of `--limit`.

## [2.1.1](https://github.com/attenlabs/hotato/compare/v2.0.2...v2.1.1) (2026-12-09)

The first release of this work on PyPI. The v2.1.0 tag was cut but not published: the Windows and Python 3.10 fixes below came first.

### Added
- A contract test over every registered command: the order of `hotato --help`, one `Exit codes:` line per help, the structured JSON error and exit 2 on a usage error, and no crash with no arguments.
- One test runs the whole chain offline: `scenario generate`, `simulate` with a persona and a tool mock, `judge`, the results store, a `monitor` alert, `pin` and `prove`. It includes the `ui` and `ab` steps.
- `docs/EGRESS.md` is rewritten for the current package: every module that can open a connection, start a server or download weights, with the command or flag that turns it on and its default. A test fails when a module with a network path is not listed.
- `hotato-mcp` has one tool per job beyond the core loop: `simulate`, `scenario`, `judge`, `redteam`, `load`, `improve`, `monitor` and `ui`. Each takes an `action` (or `mode`) and is listed only when its command is installed. Long runs stop after `timeout_sec`; remote targets, paid phone calls and alerts stay off until the operator sets `HOTATO_MCP_ALLOW_REMOTE_TARGET=1`, `HOTATO_MCP_ALLOW_TELEPHONY=1` or the call passes `send_alerts=true`. The server also offers two prompts, `simulate_before_release` and `watch_production`.
- Two Agent Skills, `simulate-before-release` and `watch-production-calls`, mirrored into the Claude Code plugin.
- `hotato init` writes a "Beyond the core loop" block into the AGENTS.md section (and `init --agents` into its registration) naming the simulate, judge, red-team, version comparison (`ab`), load, monitor and console commands this install has; a line whose command is not installed is left out.
- `hotato simulate --record`: write the run to the local results store, labelled simulated.
- `hotato persona build --language LOCALE`: a simulated caller in another language (Kokoro voices for the locales listed by `hotato persona list`).
- `hotato persona build --dtmf --ivr-path` and `hotato dtmf decode`: keypad presses and IVR menu paths for a simulated caller, and a decoder that reads the keys back out of a WAV to check them.
- `hotato mock init|serve|calls`: a local mock server for the tools a voice agent calls during a simulated call, with conditional canned responses, delays, a seeded failure rate and a JSONL call log you can assert on (`--expect-tool`). Standard library only.
- `hotato simulate` is back: render a scenario into labelled `origin=simulated` conversations, run its variation matrix, voice the caller with `--audio` (tone, Piper or Kokoro voices, background noise, phone-line effects, DTMF), or drive a chat agent with `--chat`. It is a registered command (`src/hotato/sim/`, `src/hotato/commands/simulate.py`); the removal line for `simulate` is gone. See `docs/SIMULATE.md`.
- `hotato persona build|list` and `hotato simulate --persona FILE`: a persona from an accent (Kokoro/Piper voice), a background setting, a phone line, an interruption style and an emotion (speaking-rate multiplier and pitch shift).
- `hotato ui`: the console on your machine again (restored from 1.27): calls list, call page with audio, waveform and turn timeline, trends, review queue, workspaces and roles, redaction, audit log, on one SQLite file with no Docker. It also lists the calls in the local results store (`hotato ui sync-store`, `--no-store`). `hotato cloud` (serve, push, admin) returns for a team server on Postgres. Needs `pip install 'hotato[ui]'`; the core stays standard-library only. See `docs/LOCAL-UI.md`.
- `hotato redteam`: 21 adversarial probes in four categories (prompt injection, jailbreak, PII extraction, off-policy requests), run against a chat agent endpoint and scored per reply by a deterministic built-in scorer, with an optional local-model judge for undecided probes that never replaces the deterministic verdict, and written to the local results store. Probe wording is adapted from garak (Apache-2.0) and PyRIT (MIT); see NOTICE and `docs/REDTEAM.md`.
- `hotato.commands`: a package adds a `hotato` subcommand by dropping one module into `src/hotato/commands/` (or through a `hotato.commands` entry point), without editing `cli.py`. A registered command is listed in `--help` and `hotato describe` (with its own exit codes), and replaces the removal line of a command of the same name. A third-party plugin that fails to import, reuses a built-in name or fails to set up its arguments is skipped with one line and never stops the other commands. See `docs/CONTRIBUTING-PACKAGES.md`.
- `hotato.store`: one local SQLite results store (`~/.hotato/hotato.db`, or `$HOTATO_STORE`) with a versioned schema for calls, runs, results, verdicts, model judgments and alerts; packages add their own tables through namespaced migrations. The folder is created 0700 and the database 0600, and several processes can write to it at once.
- `hotato.llm`: one client for a local model server with an OpenAI-compatible API (Ollama or llama.cpp), set with `HOTATO_LLM_URL` and `HOTATO_LLM_MODEL` or `~/.hotato/llm.json`. Endpoints off the local network are refused unless `HOTATO_LLM_ALLOW_REMOTE=1`; requests never follow a redirect and ignore `HTTP_PROXY`/`HTTPS_PROXY` for a local endpoint. With no server it exits 2 and says how to start one.
- `hotato load`: load tests for a voice agent, restored from 1.x. `load caller run` places caller programs over the WebSocket sidecar at a closed concurrency or an open arrival rate across ramped stages; `load telephony run` drives provider call lifecycles. Reports p50, p95 and max latency, dropped starts and the failure rate against declared limits, exits 1 when a limit fails, and `verify` recomputes the verdict offline from the package. See `docs/LOAD.md`.
- Extras for the command packages: `sim`, `redact`, `monitor`, `ui`, `sso`, `cloud`, `scenarios`, `load`, `redteam`, `improve` and `integrations`. The core still installs no third-party dependency.
- `hotato monitor` (run, test-alert, pin, promote, trends, alerts) is back: it scores every new call on Vapi, Retell, Twilio, Telnyx, ElevenLabs, Cartesia, Bland, Synthflow, Millis, LiveKit or Pipecat as it arrives and sends alerts from your rules. Slack incoming-webhook and email (SMTP) targets, plus PagerDuty, Teams and a JSON webhook, are off until you pass a flag or set its environment variable. `hotato ingest` returns too, for a call-completed webhook. See `docs/MONITOR.md` and `docs/INGEST.md`.
- `hotato scan --from` and the monitor can pull from Ultravox, Vocode, Daily, Plivo, Genesys, Amazon Connect, Dialogflow CX and Kore again.
- `docs/RETIRED.md` no longer lists the commands the next releases bring back as registered commands (`retire.REEXPOSED`); each still prints its removal line until its package registers it.
- A `Dockerfile` that runs `hotato-mcp` over stdio from the checkout, and `glama.json` at the repository root naming the maintainer, so Glama can build a release of the MCP server and its maintainer can claim the listing.
- `hotato judge`: model-judged rubrics (task completion, hallucination against a `--knowledge` file, sentiment trajectory, instruction following, resolution, empathy) on the local model, and deterministic transcript assertions (`judge assert`). Judged results are labelled non-deterministic, kept apart from the timing verdicts, and advisory unless `--gate`. See `docs/JUDGE.md`.
- `hotato generate --describe "SENTENCE"`: a local model (Ollama or llama.cpp, through `hotato.llm`) writes one test scenario from one sentence; with no model reachable it exits 2 and says how to start one. `--from-prompt FILE --llm` writes the whole set with the same model.
- `hotato generate --from-dataset FILE`: one scenario per row of a `.csv` or `.jsonl` file (goal, success criteria, forbidden, tools, any other column as a `{{variable}}`); a bad row exits 2 naming the file and line. See `docs/SCENARIOS.md`.
- `hotato scenario init|generate|validate`, `hotato generate --from-prompt|--from-call` and `hotato suite run` are back as registered commands, with the same files and exit codes as 1.27.0. `generate` no longer takes `--judge-provider`; the model is the local one.
- `@hotato/sdk` TypeScript client restored under `sdk/typescript` (typed `runSuite` and `verifyContracts` over the CLI's JSON; counterexample calls dropped because that command left the CLI in 2.0). Built and tested here; not published to npm.
- `hotato.sdk` Python facade restored from 1.27 (`run_suite`, `run_single`, `verify_contracts`, `replay`, `investigate`, `transcribe` and their typed results; the counterexample functions are not restored). See `docs/SDK.md`.
- `hotato prove --ab` (also `hotato ab`): the same pinned calls, and optionally the same caller variants, replayed against two agent versions; reports each pass rate, the difference with a Newcombe interval, the paired McNemar p-value and a verdict that is `b_better` or `b_worse` only when the interval excludes zero. See `docs/AB.md`.
- `hotato improve`: a loop where a proposer (your coding agent via `cmd:`, the local model, or a value sweep) suggests a changed prompt or settings file, the suite is replayed against it, and the better one is kept; writes `improve.patch` and never your config or any vendor. See `docs/IMPROVE.md`.
- `hotato release compare` (also `hotato prove --release`): the per-dimension, digest-exact diff of two registry releases returns, with `docs/RELEASE-COMPARE.md`. `ab`, `improve` and `release compare` also record each run in the local results store.

### Changed
- Model weights are never downloaded on first use: `check --transcribe`, `simulate --audio --tts kokoro` and the pyannote and Sortformer diarizers stop with the `hotato models pull` line when the weights are not cached. `HOTATO_ALLOW_MODEL_DOWNLOAD=1` allows the download.
- The drive module places a billable call only with `HOTATO_DRIVE_OPT_IN=1`.
- `hotato cloud`: cookie values are now sealed with a key derived from `HOTATO_CLOUD_SECRET`, so changing that secret signs everyone out. An artifact the server rejects gets a 422 with a fixed body; the reason goes to the server log only.

### Fixed
- `hotato ab` labels each agent by the words where its command differs from the other's (`cmd:python ... --v1` against `cmd:python ... --v2`), so two versions of one agent no longer both show as `cmd:python` in ab.json, ab.md and the text output. Shared words never appear in a label, and a differing word that looks like a credential shows as `REDACTED`.
- `hotato doctor --for judge` with `HOTATO_LLM_MODEL` set now checks that the local model server answers, and reports it missing (exit 1) when nothing is listening instead of saying ready.
- `hotato dtmf decode` given a file that is not a WAV exits 2 with one error line (JSON under `--format json`) instead of a traceback and exit 1.
- `hotato redteam --list --format json` prints the probe list as JSON (probes and categories) instead of the text table.
- `hotato load caller run` refuses a `--target-ws` that is not a loopback address without `--allow-remote` before any call is scheduled: exit 2, no package written.
- `pip install 'hotato[load]'` (and `hotato[all]`) installs on Python 3.9: aiortc, whose PyAV has no 3.9 wheel, is left out there.
- docs/INGEST.md: the webhook handler example runs `hotato ingest --stack vapi --event ... --out ...`.
- `hotato simulate` given a test case from `hotato generate` says what the file is and that `hotato scenario generate` turns a prompt into simulate scenarios.
- `hotato.store`: several processes writing at once no longer fail with "database is locked" on a slow disk. The store runs SQLite's WAL mode with `synchronous=NORMAL`, which stays corruption-safe and does not wait for an fsync on every commit.
- A registered command's help prints one `Exit codes:` line; commands that wrote their own line printed it twice, with the generic line after it.
- `docs/RETIRED.md` no longer says commands moved to a private repo for commands that are back (`doctor` is listed as running, and the page says that returned commands are not listed).
- `hotato simulate --chat --record` writes the run to the results store (it was ignored with `--chat`), and the printed next step is `hotato judge run --transcript` instead of a command removed in 2.0.
- `hotato generate --from-prompt` writes cases that carry `kind: hotato.test-case`, and `hotato scenario validate DIR` accepts them, reads a generate folder's `scenarios/` and skips its `evaluators.json` and `prompt-tests.json`, so generate then validate exits 0.
- `hotato persona` and `hotato mock` and every subcommand end their help with an `Exit codes:` line; `hotato load telephony` and `hotato load caller` take `--format`.
- `hotato.llm.is_local_url` no longer treats the documentation ranges (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24, 2001:db8::/32) as local; only loopback, private, link-local, unique-local and localhost names are.
- Windows and Python 3.10 fixes: `hotato improve --proposer cmd:` keeps the backslashes of a Windows path (it split with POSIX escaping); the `hotato-mcp` tools stop a run that overruns `timeout_sec`, or a console that does not start, as a whole process tree on Windows (`taskkill /T`; `os.killpg` is POSIX only), and check whether the console is running without `os.kill(pid, 0)`, which on Windows sends Ctrl+C; `hotato init` loads when `tomllib` is missing or its import is refused with `ImportError`.

### Documented
- ElevenLabs: the conversation audio endpoint documents no per-party channels (checked 8 Dec 2026), so `hotato scan --from elevenlabs` stays on the mono path with `--allow-mono`; see `docs/INTEGRATIONS.md`.

## [2.0.2](https://github.com/attenlabs/hotato/compare/v2.0.1...v2.0.2) (2026-12-08)

### Fixed
- `hotato check --demo --format csv --out DIR` writes `events.csv`, `frames.csv` and `envelope.json` into `DIR` for the bundled demo battery, as the docs and 2.0.0 notes promise; it exited 2 with a usage error before.

## [2.0.1](https://github.com/attenlabs/hotato/compare/v2.0.0...v2.0.1) (2026-12-08)

### Fixed
- A report opens in a browser only for a person at an interactive terminal; scripts, timers and coding agents get the path (#180).
- `hotato-mcp` is published to PyPI alongside `hotato`, so `uvx hotato-mcp` installs it; each project is uploaded on its own (#181, #182).

## [2.0.0](https://github.com/attenlabs/hotato/compare/v1.27.0...v2.0.0) (2026-12-08)

hotato 2.0.0 is the core: five commands, `check`, `scan`, `pin`, `prove` and `init`. Your voice agent cuts callers off; hotato finds where on your real calls, names the setting to change, and holds a pinned failure red in CI until it is fixed. The removed commands are still in 1.x (`pip install 'hotato<2'`), but 1.x gets no fixes, security fixes included: only the latest 2.x release does.

### Added
- `hotato check --platform vapi|retell|livekit|pipecat`: one "change this" line per incident and platform, with the setting, the direction, a suggested value and why, tied to the incident's measured numbers. The HTML report shows it on each problem card; `--format json` carries it as a `fix` list per incident. Setting names and defaults come from each platform's public docs (read 7 Dec 2026). See `docs/FIX.md`.
- `hotato check --from vapi|retell --agent-id ID` (or `--call-id ID`): with the API key, reads the agent's live config with GET requests and says from what value to what value. Never writes to the platform.
- `hotato-mcp`: an MCP server over stdio with one tool per command (`check`, `scan`, `pin`, `prove`, `init`); each returns the command's `--format json` output and exit code. Install: `uvx hotato-mcp`. Listed in `server.json` for the MCP registry.
- Three Agent Skills in `skills/` (find the talk-over, pin and prove a fix, add the CI check), and a Claude Code plugin that bundles them with the MCP server: `/plugin marketplace add attenlabs/hotato`.
- `hotato init` writes a marked hotato section into AGENTS.md (and CLAUDE.md when it exists); a re-run refreshes only that section. `--no-agents-md` skips it.
- `src/hotato/schema/output.v1.json`: the stable top-level keys of each command's `--format json` output. `pin`'s JSON now carries `tool` and `kind`.
- A refusal (exit 2) names the next command to run.
- The HTML report and the PR comment end with one line on adding hotato to another repo; the existing attribution opt-out removes it.

### Removed
- 79 commands. Each now prints one line to stderr naming what to use instead and exits 2, so `--format json` output stays valid. The full table, with the replacement for each, is `docs/RETIRED.md` (generated from `src/hotato/retire.py`).
- Folded into `check`: `run`, `autopsy`, `report`, `export`, `doctor`, `demo`, `start`, `diagnose`, `plan`, `explain`, `investigate` and `trust` (now flags: `--onset`, `--out`, `--format csv`, `--demo`, `--diagnose`, `--fix-plan`, `--explain`, `--rank`, `--trust-only`).
- Folded into `scan`: `capture` and `pull` (`scan --from STACK --call-id ID`, `scan --from STACK --since WINDOW`). `investigate label` is `pin --promote REF --expect yield|hold`; it writes the contract and no longer writes a separate signed label record.
- Cut from the package: the team app and its extras (`cloud`, `sso`), `hotato ui`, `hotato monitor`, the simulated-caller and conversation-test commands (`test`, `suite`, `rubric`, `simulate`), the daily benchmark (`bench/`), the self-host deployment files, the webhook templates (`init webhook`), the voice failure atlas sources, the 1.x agent skills and plugin (replaced by the three skills and plugin above), and the docs and examples for each. The simulated-caller and conversation library modules stay importable.
- The Action takes `contracts` only; the `suite`, `test`, `agent`, `parallel`, `trace`, `state`, `gate-advisory` and hosted-app inputs are gone.

### Changed
- One pitch on every surface (README, PyPI, AGENTS.md, llms.txt, CITATION.cff, the package docstring and `pyproject.toml`).
- `hotato describe` and docs/CLI.md list the five commands first; the first-run screen ends on `hotato pin APX_ID`.
- The reference agent moved to `tests/fixtures/reference-agent`.
- `hotato check` refuses a FIFO or other non-regular file with "not a regular file" instead of blocking on it.
- The measurement-error benchmark (`python -m hotato.benchmark`) stays; it backs the published 20 ms median caller-onset error.

### Fixed

Fixes made before the cut. Those in the team app, `hotato ui` and `hotato monitor` shipped in 1.27.0, the last 1.x release. 1.x gets no fixes now: only the latest 2.x release does.

- `hotato check`: an overlap inside a caller run the echo check flags is no longer a CRITICAL barge-in. On the bundled echo call (`07-echo-bleed`, where the agent is right to keep talking) the same output used to raise a CRITICAL BARGE-IN and say the caller audio was probably echo. That overlap is now an ECHO SUSPECTED warning at the same rank, with its measured overlap and a `downgraded_from` block; it cannot be pinned, the scorecard does not count it as an interruption, and the turn-taking checks (`check_recording`) and the team app's call moments read it the same way. On the 10 bundled calls scored against their own labels: 8 right, 2 partly right, 0 wrong (was 7, 2, 1).
- Channel swap warning: a second rule catches swapped calls where the caller really speaks first, which the who-speaks-first rule could not see. It fires when each channel has 2 or more turns and the channel mapped as the caller talks at least 1.5 times as long overall, in a longest turn at least 1.5 times the agent's. Still warn-only. The warning now names the exact flag (for example `--caller-channel right`), and `swap_check` carries `fired`, `turns`, `longest_turn_sec` and `fix_flag`. 0 false warnings on 164 repository recordings in their correct order; see `docs/CHANNELS.md`.
- `hotato check`: a LATENCY SPIKE (a 2.0 to 5.0 s reply gap) says "slow reply" in its sentence instead of "dead air", so the label and the sentence agree. DEAD AIR is unchanged.
- Team app: a call pulled or webhooked from a platform keeps its reply times. Keeping the call's speech timeline replaced the whole `timeline` record and dropped the timing block the scoring step had stored, so reply P50/P95 read "-" on the Calls list and the call page and "no data" on the Overview and Trends for every customer call, and the slow-reply rate read "no data" beside slow-reply faults. The timing keys are now kept (`evidence.merged_timeline`). Calls 1.26.0 stored without them are measured again from their kept recordings: the worker's monitor phase and `monitor-tick` run a bounded `monitoring.backfill_timing` pass (50 recordings a pass; a measured database reads no rows), and the call page measures its own recording once when the block is missing.
- Team app: the Trends tab shows in the project navigation on every page. The template looked the route up in `app.routes`, which the pinned FastAPI lists as router wrappers, so the tab never rendered.
- Alerts: a missed-interruption rule (and an "any fault" rule) no longer fires on an interruption the agent yielded to ("agent went silent after ..."), which the call page reads as a pass. This applies to `hotato monitor` rules in the open-source CLI as well (`incident_type: barge-in` and `any`), since both read the same rule code.
- Alerts: end-of-call webhooks seconds apart no longer re-fire a rule inside its cooldown. Each run read the rule state at its start and wrote it back whole at its end, so overlapping runs each judged the rule on stale state. Monitor runs of one project (scheduled, "Pull calls now", webhook, upload) now take turns under a per-project lease, and each re-reads the state once it holds it.
- Team app upload: an uploaded recording keeps its recording, speech timeline and reply times like a pulled call, so an uploaded failure plays on its call page and pins into the test set. A compressed upload is kept as the WAV it was scored on.
- Team app: the demo's sample calls no longer count as a new customer's own calls, so a new self-serve project opens on the setup steps and the Overview offers "Pull calls now" until a call of its own arrives.
- Team app: "Add to test set" (bulk and on the call page) pins only a talk-over or missed interruption that failed. A call that failed for dead air or a slow reply, which a contract cannot pin, is named with what failed and nothing is pinned, instead of pinning an interruption the agent yielded to.
- `hotato ui` opens on a new **Your results** page: the calls, incidents and pinned contracts that `hotato check`, `hotato scan` and `hotato pin` wrote in the folder it starts from (`hotato-output/` and `contracts/`; `--results DIR` for another folder), each call linked to its report, with a `?format=json` mirror. Before, the viewer opened empty after a user's checks. Its empty states and messages now name current commands (`hotato ui --production-db DB --score-production`, `hotato monitor run --stack STACK`, `hotato test new`, `hotato test calibrate`) instead of the retired `console`, `serve`, `release`, `production`, `fleet`, `scenario init` and `rubric calibrate`; a test fails on any retired command in the viewer's strings.
- README: the badge line now creates its input first (`hotato contract verify contracts --format json > contract-verify.json`, then `hotato prove --badge contract-verify.json`) and says `--url` is needed outside a GitHub checkout; `hotato monitor run` shows its required `--stack`.
- `hotato init starter` pins the scaffolded workflow's `pip install hotato` to the release that wrote it.
- The Action's job summary for a contracts run leads with a Turn-taking row that carries the verdict (FAIL with the failing contract and its talk-over), shows the five conversation lanes only when a check ran in them, and names the rest once as not run, instead of five NOT_RUN rows under a FAIL headline.
- `hotato pin` keeps check's number for the moment (`pin.check_overlap_sec` in the JSON) and, when it differs from the contract's talk-over, says why under the `measured:` line: check counts the overlap inside the caller's burst; the contract counts from the caller's onset to the agent's yield or the window end, the number `prove` re-checks (the demo: 2.48 s and 2.50 s).
- The `check` HTML report names faults the way the CLI does: "Missed barge-in: ... kept talking 2.48 s" (two decimals, as the CLI prints), a "Barge-in: agent stopped for N of M" tile that counts the missed ones, and a "Talk-over: agent started first" tile, so a missed barge-in no longer sits beside "Agent talked over the caller: 0 times".
- The folder scan's note now says the score, when one is shown, is the measured share times 100 with nothing blended in, instead of calling the health figure "never a blended quality score" under the score line.
- The front-door commands print their own names: `check --rank` heads its output `hotato check --rank` and offers `hotato pin --promote REF --expect yield` to label a moment (it printed the retired `investigate` and `investigate label`); `prove --before/--after` prints `hotato prove:`; `check --trust-only`, `--explain`, `--diagnose` and `--fix-plan` name themselves, and the fix plan's next steps use `prove --before` and `check --diagnose`; `contract verify` no longer points at the retired `drive`. A test runs the front-door commands and fails on any retired command they print.
- `hotato pin --promote FILE#N` no longer needs `--id` and `--out`: it writes to `contracts/` and names the contract from the recording, the moment and the expectation (`call-8s-yield`), as the docs show.
- `hotato check --demo --out PATH` writes the report to PATH as well (it ignored `--out`).
- `hotato scan --from STACK --allow-mono` parses, as the integration docs show; the stacks that know their channel layout imply it.
- A report-writing command (`analyze`, `report`, the folder dashboards) no longer opens a browser when `HOTATO_NO_BROWSER` or `CI` is set, the same rule `hotato ui` follows; it prints the path instead.
- Docs: the `check`/`scan --from` flag table says `--since` and `--out`; the Twilio pull example uses `--call-id`.
- Missing-credential errors read as sentences and name the command run: "monitor needs a Vapi API key", "hotato scan --from vapi needs a Vapi API key" (it named the retired `vapi health`).

## [1.27.0](https://github.com/attenlabs/hotato/compare/v1.26.0...v1.27.0) (2026-12-08)


### Added

* prove --variants tests a fix against caller-timing variants of the failed moment ([#172](https://github.com/attenlabs/hotato/issues/172)) ([cdc5e82](https://github.com/attenlabs/hotato/commit/cdc5e82a2db928d0c4f5258b25dc26c962a23c1d))
* report call drawer, pass/fail chips, prove before/after ([#173](https://github.com/attenlabs/hotato/issues/173)) ([d1c350c](https://github.com/attenlabs/hotato/commit/d1c350c5cb5b6c0754a76f1baf420816f5751a85))


### Fixed

* echo overlaps are warnings, swapped-channel warning, slow-reply wording ([c57879f](https://github.com/attenlabs/hotato/commit/c57879ffe3629841799f3cc994284efccacbaadd))


### Documentation

* call retired importers third-party, neutral test comments ([140e2be](https://github.com/attenlabs/hotato/commit/140e2be1085284b64c1fb6d96a74c6b0c72f57e4))
* coverage page lists hotato's platforms and how calls arrive ([483d447](https://github.com/attenlabs/hotato/commit/483d447f8425eae4ef8fb0bdeecaf3218f531574))
* coverage page lists hotato's platforms and how calls arrive ([95f898a](https://github.com/attenlabs/hotato/commit/95f898a468ea2d75089d14d9b3335439afc39123))
* the yielded-interruption skip applies to CLI monitor rules too ([f2ec8be](https://github.com/attenlabs/hotato/commit/f2ec8be7486bf27dd39b70f50c0be8ce89acd98e))

## [1.26.0] - 2026-12-07

### Added
- Team app trends page (`/p/{id}/trends`): period tabs (24 hours, 7, 30, 90 days) with reply P50 and P95, talk-over rate, dead-air rate and slow-reply rate over time as server-drawn inline SVG (no script, gaps for days with no calls, values on hover), a per-agent table that links to the agent's trends and calls, and the definitions from the timing glossary as tooltips. Deploy markers: a new `deploys` record shows as a diamond on every chart; post one from a release pipeline with `POST /api/v1/projects/{id}/deploys` (`label`, optional `at`, `version`, `agent_id`; ingest token), list with `GET`, remove with `DELETE .../deploys/{id}`, or add one on the page. The overview shows the 7-day timing tiles and the agents pages show reply P50/P95 and a trends link.
- Which channel is the caller: no voice platform documents the channel order, and a swapped recording silently turns a missed interruption into a talk-over and a warning into a critical. Every `hotato check` report, folder `hotato scan` report and `hotato scan --stereo` result now states which channel was taken as the caller and why (terminal line, `channel_mapping` in the JSON, a row in the HTML), and warns when the recording looks swapped: the channel mapped as the caller speaks first, at least 1.0 s before the other, and holds the floor longer. It only warns, never swaps. Over 196 stereo recordings from the repository fixtures and the 12 real Vapi probe calls it raised 0 false warnings in the right order and warned on 161 of 196 (82.1%) of the same recordings with channels swapped; the sets are agent-first by design, so an outbound call the human answers first is not covered by that figure. `--caller-channel left|right` (also a channel number) works on `check`, `scan` (folder and `--stereo`) and every command that already took it; `right` puts the agent on the other channel unless `--agent-channel` is given. A non-default mapping gets its own report id, and `hotato pin` follows it. See `docs/CHANNELS.md`.
- Vapi: when a call has separate customer and assistant recordings (`artifact.recording.mono.customerUrl` and `assistantUrl`, else `artifact.presignedCustomerUrl` and `presignedAssistantUrl`), `hotato capture` and `hotato vapi health` build the stereo file from them with the customer on channel 0, so the order is known. Otherwise they use `artifact.recording.stereoUrl`, then `artifact.presignedStereoUrl`. The docs no longer state Vapi's channel order as fact. When the two recordings cannot be merged, one stderr line says so and why before the stereo file is used.
- Phone and studio audio: `hotato check` and every command that reads a recording now accept mu-law and A-law WAV, 24-bit WAV, 32-bit and 64-bit float WAV and WAVE_FORMAT_EXTENSIBLE WAV (decoded in pure Python, standard library only, to 16-bit; mu-law and A-law equal the G.711 values, 24-bit and float are within one 16-bit step), and FLAC, Ogg, Opus, MP3 and M4A through ffmpeg when it is on PATH (recognised by content, not file name). Without ffmpeg the error is one line naming what to install. `hotato scan` folders include `.flac`, `.ogg` and `.opus`.
- hotato Cloud CI loop. The GitHub Action has an app mode (`app-url`, `project`, `token`): it fetches the project's pinned test set with the project API token, runs it with `hotato contract verify`, fails the build when a moment that passed when pinned turns red or a stated gate is breached (`max-reply-p95-s`, `max-talk-over-per-min`, or the limits saved on the app's test-set page), and reports the run back so it shows under Tests. Moments that were already failing when pinned are a known-failing set (the sprint kit's `contracts-known-failing/`): listed, shown as "known failing" in the app, never failing the build, "fixed" when they pass. New API routes: `GET /api/v1/projects/{pid}/testset`, `GET .../testset/bundle.zip`, `POST .../testset/runs`. Offline mode is unchanged. See docs/CI.md.
- hotato Cloud test-set schedule: hourly, daily or weekly, queued by the worker's jobs phase; set with the CI gates on a new "CI and schedule" page (`testset.install(app)` registers it).
- The workspace Security page opens with "Where your data lives" and "How long it stays": database and recording storage kind and, with `HOTATO_CLOUD_REGION` set, the service region; credential storage; the workspace's own retention days; redaction; deletion grace.
- Team app timing layer (`hotato.cloud.timing`): one definition per turn-timing metric, computed by the engine `hotato check` runs, so a call's numbers equal `hotato check --format json` on the same file. Per call: reply time per caller turn (end of caller speech to agent onset, the reply-time tile's measure), reply P50, P95 and max, talk-over count, seconds and rate per call minute, missed interruptions, dead-air count and longest, and slow replies (the CLI's latency-spike incidents: a response gap of 2.0 s up to the 5.0 s dead-air bar, the same count on a measured call, a call recomputed from stored incidents, a producer's block and the alert rules). A reply that is the same silence as a scanner gap carries that gap (`gap_s`), and the call page's slowest reply (`slowest_reply_s`) reads it, so one silence shows one number; reply P50, P95 and `reply_max_s` stay equal to the reply-time tile. Per project and period: reply P50/P95 pooled across every turn, slow-reply rate, talk-over rate, dead-air rate (share of calls), a per-agent breakdown and a daily series (`queries.timing_summary`, `timing_by_agent`, `timing_series`). A machine-readable glossary (`timing.glossary()`) states each definition. Calls stored before it are recomputed on read from their stored incidents (talk-over and interruptions read unmeasured on a call with no two-channel record); `timing.backfill` measures stored recordings for reply times and marks a recording it cannot measure with the reason, so a rerun skips it. The cloud monitor measures each call's timing when it scores the recording (`monitoring.timing_for_scored`, `attach_timing`), and monitor events may carry the block as an optional, validated `timing` key, which the call stores. A period or day with no calls has no figures (None), never 0. The call page's evaluator panel judges Slow reply on those latency spikes and shows the slowest reply (the old reply-max row is now "Reply time: max", a figure with no verdict); each turn-timing row carries its definition as a tooltip and a "?" link to the definitions on the Evaluators page. A call threshold a project saved on `longest_silence_s` (now a simulated-case metric) carries to `dead_air_longest_s` unless that has a threshold of its own.
- hotato Cloud connect: saving a platform key tests it against the platform first; a rejected key shows the platform's error and is not saved. An accepted key starts a pull of the recent calls at once and turns the hourly monitor on (an owner's own schedule is kept), so new calls are scored without a click.
- hotato Cloud: "Set up the webhook for me" points a project's Vapi assistants (`server.url`, an ingest-scoped header token, `end-of-call-report`) or Retell agents (`webhook_url`, `call_analyzed`) at the project's ingest URL through the platform's API on the owner's click; an agent that already sends elsewhere, or whose phone number or organization has its own server URL (Vapi's organization URL is read best-effort from `GET /org`, which its public OpenAPI paths do not list; if the read is refused the owner confirms none is set), is left alone and named; the lists are paged and the header token is created once per project. A server with no public address, and every other platform, gets the URL and header with copy buttons.
- hotato Cloud upload: `/p/<id>/upload` scores recordings (WAV, and mp3, m4a, mp4, ogg, opus, flac, webm, aac through ffmpeg) with the monitor's own engine, plan usage and alert rules; the same file twice is one call; an unreadable file is named and not stored.
- hotato Cloud alerts: an alert history with the call linked, the fired count read from the calls, "Send a test alert" to every saved destination except PagerDuty, plain metric and fault names, and a rule form that shows the fields of the chosen kind. Reply-time P50/P95 and talk-over-rate metrics are offered in the rule form once the monitor evaluates them.
- hotato Cloud sign-in, sign-up and setup open with one line on what hotato does and, when plans are on, the free allowance (500 scored calls a month, from `plans.py`).
- Team app: a call pulled or webhooked from Vapi or Retell, or pulled from Twilio, now keeps its evidence like a demo call: the two-channel recording the monitor scored (for Vapi, the stereo file `hotato capture` builds from the separate customer and assistant recordings when the call has them), the speech timeline the call page draws and pins from, and the vendor transcript (Vapi `artifact.messages`, Retell `transcript_object`; taken from the webhook event itself, else one request for the call record). The call page plays it, the call list search finds its words, and "Add to test set" pins its failures. The workspace's retention settings remove the recordings and transcripts again; a backfilled call already past the calls retention window is skipped (not scored, stored or alerted on), one past the recordings or transcripts window is stored without what that window removes, a recording the artifact bucket refuses waits in the database (up to 25 MB a file, 500 MB a project) until the project's next monitor run uploads it from any instance, a recording that cannot wait there is not kept and its call page says so, and deleting the project deletes its recordings.
- Team app: every alert transition (fired, with whether a destination took it, or resolved) is stored with the call it fired on, for an alert log and a fired count that include webhook calls (`monitoring.alert_log`, `monitoring.alerts_fired`).
- Team app: an account opened by email link gets the demo workspace's failing calls as removable sample calls in its first project, as the install's first owner already did, so it has a call to play and pin before it connects a platform.

- The retire-first release of the command cuts (one job: turn-taking regression tests for voice agents). 175 of the 216 command paths are retired: each still runs exactly as before, prints one line to stderr (`hotato <old> is retired and goes in the next release; use: hotato <new>`, or `no replacement: <why>`), and is left out of `--help`, `hotato lab --help` and the command reference. Stdout, including JSON, is byte-identical; `HOTATO_NO_RETIRE_NOTICE=1` silences the line. One table (`src/hotato/retire.py`) is the source of truth; `docs/RETIRED.md` lists every row by wave (15 paths in wave 1, 108 in wave 2, 52 in wave 3). Removal comes in a later release.
- The replacements accept what the old commands did, by delegating to the existing code: `check WAV --onset T --expect yield|--out report.html|--format csv --out DIR|--trust-only|--rank|--explain R|--diagnose R|--fix-plan R`, `check --demo --all`, `scan --from STACK [--since W --limit N --dir D --call-id ID]` (the nine vendor commands, `pull`, `sweep` and `capture`), `pin --stereo|--promote|--inspect|--pack|--unpack`, `prove --badge|--candidate|--release|--tolerances` (and `--before/--after` on WAVs), `test run --assert|--rubric`, `test packs|verify|validate|generate|calibrate`, `monitor run --webhook`, `connect --setup STACK`. A test runs every printed replacement on the same input as its old command and compares exit code and stdout.
- `docs/RETIRED.md`, generated from the table by `scripts/build_retired_doc.py`.
- `hotato pin` saves timing limits in yield contracts (yield within 1.5 s, talk-over at most 1.5 s; `--max-time-to-yield`, `--max-talk-over` override) and prints the replay command, so a very late yield fails and a fixed agent can turn the gate green.
- The root Action runs `hotato prove` for contracts runs (writes `proof.json`, takes `replay-agent`) and emits one `::error` annotation per failing contract on its `contract.json`; an installed hotato without the prove outputs keeps the old `contract verify` run.
- `hotato setup --stack livekit` and `--stack pipecat` print the one-line integrations (`HotatoReporter`, `assert_turn_taking`, `HotatoObserver`, `turn_taking`) and the check, pin, prove steps, instead of the Egress and audio-buffer recipes.

### Deprecated
- Every command in `docs/RETIRED.md`. Not retired in this release: `analyze`, `init starter`, `contract create`, `contract verify` (the proof-sprint kit runs them), `monitor` and `metrics`.

### Changed
- Team app calls list and call page: the list shows reply P50, P95 and max, talk-over count, dead-air longest and slow replies per call, from the timing layer, with each column's definition on its heading and under the table; headings sort the page (the whole match once the route passes `sort`); a column over its threshold is marked; fault chips use the four fault names and one colour each, filled when critical. The first column stays in place when the table scrolls sideways, the list fits at 1280 px with no page overflow and swipes on a phone, and a note shows while a filter or sort loads. The call page shows reply-time tiles, one row per fault with its time, length and definition, an events table that matches the waveform, and waveform labels that never overlap; a call without a recording keeps its transcript, facts and events.
- Team app data layer: the four fault names everywhere, talk-over, missed interruption, dead air and slow reply (the old app names barge-in and latency spike map onto them; alert rules take either). The 0-100 stability score is retired from the evaluators. A call's talk-over seconds now count only moments where the agent started over the caller; a caller cut-in the agent kept talking through is a missed interruption, so the demo call reads 0 s of talk-over and one 2.48 s missed interruption instead of "Talk-over: pass" beside a talk-over total. Turn verdicts read "did not yield: missed interruption, 2.48 s over the caller"; the timeline's overlap bands are labelled "Both talking".
- The billing page no longer says "Ask the operator of this service": a plan with no checkout link falls back to the billing contact (`HOTATO_CLOUD_BILLING_URL` / `_EMAIL`), and with neither set the plan shows no upgrade line. Start-up logs each unset `HOTATO_CLOUD_CHECKOUT_PRO` / `_TEAM`, and a second line when the contact fallback is unset too. The "limit reached" notice links to the plans (`See plans`). The Security page's SSO-unavailable note is plain customer wording.
- `hotato scan` / `investigate` list fewer non-problems, by a new scan-layer `ScanConfig` (`hotato.scan.ScanConfig`, passed as `scan_cfg=`; `ScanConfig.legacy()` is the old listing). The scorer (`hotato check`, `run`, `--expect`, the goldens) and the vendored engine are unchanged. A caller's turn ends after 0.7 s of silence in the scan walk (the scorer's stays 0.20 s); a response gap ends when the caller speaks again; overlap is the continuous run from the caller's onset and under 0.25 s is not listed; a short caller burst the agent talks through (backchannel, up to 1.0 s) and a longer cut-in the agent yields to within 0.75 s are not listed, while an agent that stops for a one-word burst, or stops later than 0.75 s (up to 1.5 s, quiet 0.5 s or more) for a burst of any length, still is; one incident per event; silence that runs to the end of a recording and is under 15 s is not listed as an agent that stopped; the scan VAD also ignores anything more than 30 dB below the channel's own speech peak. Values without a published source are marked "tuned on the dev set" beside each field in `ScanConfig` and in `METHODOLOGY.md`. Known miss: a brief, quiet interruption the agent talks through looks like a backchannel and is not listed (`corpus/vapi-defaults` script 10).
- `hotato scan` / `autopsy` / `check`: one talk-over stays one incident across a pause of up to 0.25 s in either voice (a breath, a comma) and is measured across it; an agent that starts inside a caller's short pause is a talk-over. The demo call reads one 2.48 s talk-over at 2.00 s (2.50 s planted; was 2.51 s at 1.99 s), and `hotato start --demo` re-measures it as 2.5 s. A caller sound of 1.0 s or less inside a wait ("hello?", a cough) no longer splits it in two. Gap, yield and stop times are read from the last frame of energy instead of the detector's padded edge, about 0.15 s earlier: a yield that read 0.51 s reads 0.36 s, a silence that read 5.66 s reads 5.81 s.
- `hotato autopsy` / `check` reply times now read from the end of caller speech without the VAD tail pad, typically 0.15-0.25 s longer than before, and use the scanner's own walk, so a reply time equals the listed wait for the same silence (to 0.02 s on the 49 bundled, demo, Vapi-defaults and gold-suite recordings, where it was 0.15-0.23 s short, and 1.70 s short on one call where caller noise the scanner's gate ignores was read as a new turn). The autopsy-02 example's slowest reply reads 5.30 s, the same as its dead air (was 5.14 s). A reply after the agent and the caller stop together is counted from the agent's stop, as the wait is; a caller sound of 1.0 s or less inside a wait does not restart it. Incident decisions are unchanged: `bench/precision_eval.py` and `bench/precision_heldout.py` read the same before and after.
- The scan result carries `unlisted`: the moments the listing leaves out (a cut-in the agent yielded to promptly, a backchannel it talked through), each `"listed": false` and not counted in `total_candidates`. The team app's yield and hold verdicts read them with the listed moments.
- Measured by `bench/precision_eval.py` (dev: 24 calls the values were tuned on) and `bench/precision_heldout.py` (300 labelled TurnFault-2ch synthetic calls, split by call number into a development half and a held-out half): on the held-out clean calls per-event precision 24.6% -> 47.8% and false alarms per clean minute 6.70 -> 2.06, with all 85 planted faults found before and after; dev planted faults 6/6 before and after. See `docs/VALIDATION.md`.
- `hotato prove` opens with whether the agent was tested: "PASS (frozen clip): this re-scored the frozen clip; it did not test your agent." or "this tested your agent". Contract verify summaries and PR comments carry the same "FROZEN CLIP" line.
- `hotato prove` marks a frozen contracts run the same way everywhere: `(FROZEN CLIP)` in its first line and proof.md headline, and `mode: frozen` on the contracts lane in proof.json. The setup text for LiveKit and Pipecat prints the paths the reporters really write and the honest replay routes (`livekit:ws://`, `pipecat:ws://`, or a `cmd:` that speaks hotato.replay.v1). The runnable LiveKit Track Egress recipe moved to docs/integrations-pipecat-livekit.md.
- A yield that fails only the talk-over limit is annotated as talk-over, not as a late yield.
- `hotato ui` runs the local viewer that needs no extra package (the workspace server `serve` has always been, with its flags: `--port --host --token --no-open --registry --production-db --score-production`). It used to start the cloud-backed console and fail on a basic install asking for 7 packages. The old console keeps running as `ui --demo|--watch|--dir|import` (retired, needs `hotato[cloud]`). `serve` and `console` are retired in its favour.
- `hotato --help` lists 10 commands (it listed 26) and `hotato lab --help` 5 (it listed 58); the command paths shown in help fall from 188 to 41 of 216 registered. The START HERE block, the core loop and the README teach `check`, `scan --from`, `pin`, `prove`.
- The command reference (`docs/CLI.md`), README, `docs/` and the agent skills no longer teach a retired command; pages that document only a retired command moved to `docs/retired/`. The red-team skill is removed (it taught only `simulate`).
- `hotato describe` marks each retired command (`surface: retired`, with its wave and replacement).
- `hotato check --help`, its banners and its errors say `check`; `autopsy` stays a working spelling.
- README: the Atlas is described without hand-typed counts, the 20 ms claim carries the full benchmark command (`--scenarios corpus/real/scenarios --audio corpus/real/audio`), and the integrations are grouped by what they can do (pull both channels, run inside your pipeline, mono only, no stored recording).

- The bundled example calls where the agent yields promptly (`01-hard-interruption`, `03-filler-start`, `04-correction`, `05-telephony-8khz`, `08-rapid-turn-taking`: the agent goes quiet 0.34 to 0.51 s after the caller cuts in, inside each scenario's own limit) now give 0 incidents in `hotato check` and `autopsy`, where 1.25.2 listed a WARNING barge-in: the agent did what the scenario expects, the scorer passes all eight examples, and the yield is in the scan result's `unlisted` moments. `02-backchannel-mhm` lists nothing (the agent holds through three backchannels), `06-double-talk` keeps its warning (a 0.91 s yield), `07-echo-bleed` keeps its critical barge-in with the echo warning, and the two `hotato demo` calls keep their critical incidents. `tests/test_bundled_examples.py` pins what every bundled call shows.

### Fixed
- `hotato autopsy` / `check`: the "agent stopped" count on the interruptions tile was always 0, and every barge-in card said the agent kept talking, because the incident dropped the scanner's `agent_reaction`. Incidents now carry it (also in the JSON and the stored envelope); the bundled double-talk example reads 1 of 1. A barge-in the agent stopped for is explained by what happened: stopped within 0.75 s (the scanner's `yield_ok_sec`) for a short sound reads as stopping for a possible "mhm" with no setting suggested, since no threshold separates "mhm" from "stop"; stopped later reads as a late stop with the slow-yield setting.
- `hotato contract verify --replay` against a `cmd:` agent that dies mid-call now always says why: when the write to the agent fails with a broken pipe, the replay waits briefly for the process to exit and adds the tail of its stderr to the reason, and does the same when the agent's output closes. On a fast or loaded machine the reason used to read only "stopped reading audio". A test with an agent that exits before reading pins it.
- Long calls: input health (`hotato check`, `hotato trust`) reads a two-channel file in one bounded pass instead of decoding the whole call into memory, `hotato check` decodes the file once for the health gate, the scan and the report instead of three times, and `investigate` shares its health-gate pass with the scan. On a generated 65-minute 16 kHz stereo call, `hotato check --format json` went from 6.4 GB to 0.14 GB peak memory and from 72 s to 61 s (71 s to 61 s of CPU), measured back to back twice on one machine; the JSON is the same apart from the new `channel_mapping` block. The sample-level leakage check on a recording over ten minutes uses a bounded window instead of the whole signal.
- `hotato check FOLDER` checks every recording in the folder: one verdict line per call, a one-line summary, and the same folder report `hotato scan FOLDER` writes. It used to refuse a folder with "no such file".
- `hotato check --fail-on critical|warning` exits 1 when any incident is at or above that level; without it the exit code is unchanged (0 = analysed). On a folder, with `--fail-on`, any file that could not be analysed (refused or corrupt) makes the run exit 2 with a line naming it, even when the other files are clean, so a gate that analysed nothing cannot pass.
- The reviewer name written into a contract is `--reviewer` or `HOTATO_REVIEWER`, else `unsigned`, on every path (CLI pin, `contract create`, the web pin, the fleet API); the OS login (`USER`, `USERNAME`, `LOGNAME`) is never read. Help text and error messages say `hotato check`.
- CI runs the test suite on Python 3.9 and 3.13 as well as 3.10 to 3.12, and type-checks the public API (`mypy` over the modules `hotato/__init__.py` imports).
- Tests pin the call report's audio: one "Play the moment" player per problem on the bundled demo call, none with `--no-audio`, and no network references in the HTML. The report embeds only a short clip around each problem (2 MB in all at most), so size follows the number of problems, not the length of the call.
- The CI workflows `hotato init` writes ran `hotato run` whenever `fixtures/scenarios` held a file, so a lone `.gitkeep` made it refuse (exit 2); the step now needs a `.json` scenario.
- `hotato pin` (and `contract create`) wrote the operating-system login as `identity.reviewer` into contract files teams commit; it now writes `unsigned` unless `--reviewer` or `HOTATO_REVIEWER` names a reviewer.
- Type errors in `hotato.core`, `hotato.neural` and `hotato.diarize` that `py.typed` should not have shipped with (annotations only, no behaviour change).
- `hotato monitor` and the team app: an open incident now resolves once its last scored call was clean and the rule's cooldown has passed since the rule last matched, checked on each call and at the end of every cycle (no later call needed), instead of on the first clean call. A rule that flaps (a hit, a clean call, a hit) inside its cooldown stays one open incident instead of resolving and paging again on every re-open.

### Security
- Cloud: a closed install (`HOTATO_CLOUD_ALLOW_SIGNUP` off) no longer hands its first account to whoever reaches `/signup` first. With `HOTATO_CLOUD_ADMIN_TOKEN` set, the first sign-up needs that token in the form's admin token field; sign-up by emailed link never opens it. With no admin token the first account is open only to `hotato cloud serve` on a loopback address (the default bind) or with `HOTATO_CLOUD_OPEN_FIRST_SIGNUP=true`; any other bind or entrypoint refuses it (use `hotato cloud admin create-user`).
- Cloud behind an edge proxy: new `HOTATO_CLOUD_PROXY_SECRET`. A request carrying it in `X-Hotato-Proxy-Secret` (constant-time compare) counts as its `X-Hotato-Client-IP` address (else `CF-Connecting-IP`) for the rate limiter, throttles and the audit log; without the secret both headers are ignored and the address is read as before. Form posts whose `Origin` is exactly the origin of `HOTATO_CLOUD_PUBLIC_URL` are accepted as well as those matching `Host`, so the console works when the proxy forwards to the upstream's own host name.

## [1.25.2] - 2026-12-04

### Added
- `hotato badge RESULT` writes a shields.io endpoint JSON (`voice tested | hotato N/M pass`, green or red) into your repo from a contract verify, suite run or test run result and prints the README Markdown; offline, deterministic; the root Action gains a fail-open `badge` input and output. HTML reports end with one "made with hotato" footer link; `HOTATO_NO_ATTRIBUTION=1` or `hotato --no-attribution` leaves it off. See `docs/CI.md` and `docs/REPORTS.md`.

### Fixed
- `hotato leaderboard --help` and `-h` print the leaderboard subcommands and exit 0; they exited 2 with "unrecognized arguments". A test now runs `--help` and `-h` on every subcommand, nested ones included, and requires exit 0.

## [1.25.1] - 2026-12-03

### Changed
- `hotato autopsy` / `hotato check` HTML report: opens on a one-line verdict naming the worst incident and its onset second, the two-channel timeline with that span shaded and second ticks, and the one next command (`hotato pin <id>#N` for a two-channel barge-in or talk-over, else the incident's atlas entry); per-incident cards follow; recording facts and the method fold into a closed "Recording and method" section. Same numbers, same ids.
- Example clips are spoken: the 36 bundled example and demo clips that were shaped noise now carry two-voice synthetic speech (Kokoro-82M, Apache-2.0; caller `am_michael`, agent `af_heart`) on the same timing, so every verdict is unchanged. Lines, stems and the script that places them are in `examples/speech/`. The `hotato check --demo` pin id is now `apx-6b6440627a76`.

## [1.25.0] - 2026-12-03

### Added
- Replay: `hotato contract verify --replay --agent TARGET` and `hotato prove --replay-agent TARGET` stream a pinned contract's caller audio into the current agent (`cmd:` over stdin/stdout, or a `ws://` `hotato.replay.v1` bridge), record the new call and score it with the same policy, so a fixed agent turns the gate green; LiveKit and Pipecat targets and `hotato.sdk.replay`; the root Action gains a `replay-agent` input (fails closed on an older pin). See `docs/REPLAY.md`.
- Open judge: every judged score can run on a local open-weights model (default `qwen3:4b-instruct-2507-q4_K_M`, Apache-2.0); `--judge-timeout` bounds each request; redirects off the configured host are refused unless `--judge-egress-opt-in`.
- MCP: the `hotato-mcp` server no longer needs the `mcp` package; a stdlib protocol layer speaks MCP 2026-07-28 and earlier versions, with titles, annotations and output schemas on every tool, schema resources, and replay and session-monitoring tools.
- OpenTelemetry: trace ingest maps GenAI, OpenInference, Traceloop/OpenLLMetry, Vercel AI SDK, pydantic-ai/Logfire, LiveKit Agents and Pipecat spans; `trace export --format otlp-json` emits `hotato.voice.*` conventions (`docs/OTEL-VOICE-CONVENTIONS.md`).
- Monitoring: `hotato monitor --stack livekit|pipecat --sessions DIR` scores reporter and observer sessions with the existing rules and alerts; stack parity (drift rule, alert log, `monitor trends`/`alerts`/`promote`, `/monitor` and `/alerts` views, Twilio, Telnyx, ElevenLabs and Cartesia health).
- Bench: daily turn-taking bench runs; a crashed, silent or unscorable call fails every probe, and runs with rig failures are marked incomplete.
- Team app enterprise controls: OIDC single sign-on, audit log, retention, PII redaction and bulk export; identity hardening with two-factor sign-in, password policy and lockout, session limits and revoke, auditor and per-project roles, scoped expiring API tokens, SCIM 2.0, deletion with a grace period, personal-data export and signed alert webhooks.
- Simulated callers with realistic audio: persona `voice`, `noise`, `channel` (G.711, band limit, packet loss, clipping), `dtmf` and `ivr` keypad presses, and seeded `barge_in` jitter; `hotato simulate --audio` writes `caller.wav` with a stdlib tone engine, local Piper or Kokoro (`hotato[kokoro]`, multilingual); `variation_matrix.barge_in_shift_ms`; two new pack personas (`ivr-keypad-caller`, `noisy-line-caller`); `corpus/noise/fetch_musan.py` fetches the MUSAN noise subset with its CC BY 4.0 notice.
- `corpus/expand/fetch_and_label.py`: downloads more AMI meetings into a cache outside git and auto-mines floor-take and backchannel labels the benchmark reads; the labels are marked unreviewed and reported apart from the 13 curated clips.
- One page per metric under `docs/metrics/`, generated from the metric catalog and labelled deterministic or judged; a test fails when a metric and its page drift apart.
- `hotato scenario generate --doc FILE` (repeatable) and `--from-calls DIR`: scenarios from product docs (each names its doc file and line) and from caller transcripts (one replay per distinct caller goal, duplicates reported); `--prompt` is now optional, and prompt-only output is unchanged.
- `hotato import <vendor>`: bring tests over from Bluejay, Roark, Coval, Vapi, ElevenLabs or Cekura, from an export file or the vendor's API (`--api`), as hotato test cases, assertions and judge rubrics, with `import-report.json` listing every field not mapped and why. See `docs/IMPORT.md`.
- Hosted console: sign up and sign in by emailed link (`HOTATO_CLOUD_VERIFY_EMAIL`), so a self-serve Free workspace opens without an invite; links work once, for 30 minutes, and never reveal whether an email has an account.
- Supply chain: the hosted image installs a hashed dependency lock (`deploy/requirements-cloud.txt`, `--require-hashes`) on a digest-pinned base; Dependabot tracks pip and docker; CI runs pip-audit and a Trivy image scan; ghcr images are cosign-signed with build provenance and an SBOM; Cloud Build records SLSA provenance. Verify commands: `docs/SUPPLY-CHAIN.md`.
- GitHub Releases are created for every version tag, notes from this file, with the wheel, sdist and SBOMs attached; `scripts/backfill_github_releases.sh` backfills older tags.
- `docs/CLI.md`: every command with a runnable example, generated from `hotato describe` and checked in CI; `docs/CLOUD-API.md`: the hosted `/api/v1` reference from its OpenAPI document; `docs/VERSIONING.md`, `docs/INCIDENT-RESPONSE.md`, and a rewritten `SECURITY.md` (private reporting routes, response targets, safe harbour, scope, supported versions).
- Team app: `HOTATO_CLOUD_ARTIFACT_BUCKET` keeps recordings, contract bundles and review fixtures in a Cloud Storage bucket, with the artifact directory as a bounded local cache; retention and removals delete from the bucket.
- Team app: `python -m hotato.cloud worker` runs due monitors, background jobs and queued test runs once (each phase held by a database lease, so overlapping runs are safe); `HOTATO_CLOUD_BACKGROUND=queue` leaves that work to it.
- Team app: per-token and per-address rate limiting (`HOTATO_CLOUD_RATE_LIMIT_PER_MIN`, HTTP 429 with `Retry-After`), database pool sizing (`HOTATO_CLOUD_DB_POOL_SIZE`, `HOTATO_CLOUD_DB_MAX_OVERFLOW`), `X-Request-ID` on every response, and JSON logs with Cloud Error Reporting fields (`HOTATO_CLOUD_LOG_FORMAT=json`).
- Hosted Terraform: a private artifact bucket (soft delete, optional CMEK and age backstop), the worker as a Cloud Run job on Cloud Scheduler, database tier, availability and backup location as variables (today's values by default), and an uptime check plus 5xx and stalled-worker alerts for the app; `autopilot/ops/restore-drill.sh` restores into a scratch instance (prints only by default).
- CI: the full suite with the cloud and SSO extras against a Postgres service, and a build-and-start check of `Dockerfile.cloud` (no push).

### Changed
- README rewritten: one promise, one loop, banner and a shorter page; PyPI readme regenerated from it.

### Fixed
- Hosted Terraform turns plans on (`HOTATO_CLOUD_PLANS=true`), so self-serve workspaces start on Free with its limits.

## [1.24.0] - 2026-12-01

### Added
- The console as the product: `docker compose up` self-hosts it with Postgres and a seeded demo, and `hotato ui --demo` runs it on a laptop with SQLite and no Docker.
- First run: pick a voice platform, paste a key, "Pull calls now", an Agents page, a webhook receiver, and sample failing calls the owner can turn into tests.
- Call page: two-channel waveform with incident markers, a transcript synced to the audio, comments, tags, and "Add to test set"; call list search.
- Scenarios, personas, evaluators, a review queue, an alert-rule form, and scheduled runs that count against the plan.
- `hotato generate --from-prompt`: a scenario set and evaluators from the agent's own prompt (offline template expansion without a key); failed calls replay as tests.
- `hotato optimize`: reflective prompt search and a turn-taking settings search, every candidate in an audit log.
- `hotato leaderboard`: the turn-taking leaderboard battery, results file and static page.
- OpenTelemetry: an OTLP/HTTP trace receiver (`POST /v1/traces`) that maps voice spans to calls and per-stage latency.
- Eight more voice platform pulls, OpenAI Realtime live hooks, and agent-native skills, a Claude Code plugin and MCP core-loop tools.

### Changed
- Heavy console work (pulls, test-set runs, webhook calls) runs as background jobs with per-project limits; webhook tokens are redacted from access logs.

## [1.23.0] - 2026-12-01

### Added
- `hotato.integrations.livekit_reporter.HotatoReporter` (attach to a LiveKit
  `AgentSession`; scores its recording at job shutdown) and
  `hotato.integrations.pipecat_observer.HotatoObserver` (a Pipecat pipeline
  observer): each writes the turn-taking report, the two-channel recording and a
  metadata-only event log per session (docs/livekit-reporter.md,
  docs/pipecat-observer.md).
- `hotato init [--stack S] [--ci github] [--agents] [--dry-run]`: wires
  talk-over, cut-off and dead-air checks into an existing agent repo
  (`hotato.checks.json`, a pytest test on the hotato plugin, a GitHub workflow
  on the hotato Action, an AGENTS.md section between begin/end markers). The
  stack is read from the declared dependencies; nothing that exists is
  overwritten; a re-run changes nothing. Bare `hotato init` now runs this mode
  instead of exiting 2; `hotato init --agents` on its own still registers the
  agent surfaces. Starter repos: `examples/livekit-starter`,
  `examples/pipecat-starter`. `scripts/time_to_first_finding.py` measures the
  README quickstart from a fresh virtualenv (docs/INIT.md).
- Scenario `persona` block: `scenario.v1` takes an optional `persona` (`name`,
  `version`, `accent`, `speaking_rate`, `interruption`). The persona rate is the
  caller's default pace; an explicit behavior or variation-matrix rate wins.
  Bad values exit 2. Every shipped pack scenario declares one.
- Red-team probe pack (`hotato-redteam-probes`, v1): eight prompt-injection,
  jailbreak, social-engineering and PII-leakage caller scenarios, listed by
  `hotato simulate --list` and run by name. Each probe names the `hotato assert
  packs` entry that scores the agent's reply; two new assert packs,
  `prompt-injection-resistance` and `jailbreak-resistance`, pair with the
  injection and jailbreak probes; the social-engineering and PII-leakage probes
  use the existing `identity-verification-order` and `pii-leak`.
- `hotato console` gains three surfaces. `/trends`: one tile per UTC day with
  calls scored and incidents by type from `console.sqlite3` (a day without
  data reads *no data*, `null` in `?format=json`, never 0). A latency
  distribution panel on `/calls`: per hop kind, P5/P25/P50/P75/P95
  (nearest-rank) with `n` over the scored calls in the window, `INCONCLUSIVE`
  with no percentile under 5 scored calls. `/review`: a human review queue of
  flagged calls; a pass/fail label with the reviewer's name is saved as one
  JSON file per label (`hotato.review-label.v1`) under the workspace state
  directory, written only by the review form's POST.
- `hotato rubric calibrate --review-labels DIR` reads those label files and
  reports per-rubric agreement with `n` and a Wilson 95% interval, with no
  pooled number; a rubric under 10 labels reads `INCONCLUSIVE`.
- Per-stage latency: `hotato trace latency --otel FILE [--format text|json]`
  computes per turn the STT latency, LLM time to first token and total, TTS
  time to first byte and end-to-end response latency from Pipecat- and
  LiveKit-shaped OTel spans, then per call P50/P95 per stage (nearest-rank, n
  shown; INCONCLUSIVE under 5 measured turns). `hotato report --otel FILE` (or
  `--trace`) adds the stage table to the report. `trace ingest` also reads an
  OTel Collector file-exporter JSONL. Guide: `docs/LATENCY-STAGES.md`.
- Atlas ids on findings: an autopsy incident that maps one-to-one to a failure mode in
  the public Atlas (talk-over, dead air, latency spike) prints its id and URL in the text
  output, the JSON `atlas` field and the HTML report. The mapping ships as package data
  (`scripts/build_atlas_modes.py`); nothing is fetched at runtime.
- README opens with a five-line pytest test on a shipped sample call.
- Pipecat and LiveKit test integrations: one added line in an existing
  Pipecat eval (`with hotato.integrations.pipecat.turn_taking():`) or LiveKit
  Agents audio test (`await hotato.integrations.livekit.assert_turn_taking(session)`)
  captures the session audio per party and fails the test on talk-over, an
  un-yielded barge-in or dead air, with the measured numbers. A bot-side
  `recorder()` processor covers Pipecat suites run in other processes. The
  checks (`hotato.turn_checks`, stdlib only) use `hotato autopsy`'s CRITICAL
  bars as defaults and report per-turn response latency; a
  `hotato_turn_taking` pytest fixture takes any two-channel WAV. Frameworks
  are imported lazily through the existing `hotato[pipecat]` /
  `hotato[livekit]` extras. Guide: `docs/integrations-pipecat-livekit.md`;
  examples: `examples/pipecat-eval/`, `examples/livekit-pytest/`.
- OpenTelemetry export (`hotato[otel]`): `hotato autopsy --otel` (or
  `HOTATO_OTEL_EXPORT=1`) and `report.to_otel()` send one trace per call over
  OTLP, with each check as a GenAI `gen_ai.evaluation.result` event and each
  incident as a timed child span, for Langfuse, Arize Phoenix and LangSmith.
  Endpoint and headers come from the standard `OTEL_EXPORTER_OTLP_*`
  environment; an endpoint alone never turns export on. Findings only, never
  audio. Guide with the environment for each tool: `docs/OTEL-EXPORT.md`.
- `hotato autopsy WAV --trace voice_trace.jsonl`: the report draws the voice
  trace as an extra row on the same time scale, the JSON gains an additive
  `trace` block, and each incident the spans fall near gets a plain-words
  `trace_evidence` (cancel and stop timing against the caller onset; tool-call
  and first-token time inside a gap). Output without `--trace` is unchanged.
- `hotato scan DIR --against PREVIOUS [--fail-on-worse] [--tolerance SEC]`: a
  build-vs-build gate over two folder runs, matched by file name, judged on
  critical incidents only; warning changes are reported and never fail.
- Custom metrics: write a check as a plain Python function (`metric_*` in
  `./hotato_metrics/*.py`, a `--metrics PATH`, or a `hotato.metrics` entry
  point) and use it as `kind: custom` in an assertions file or a conversation
  test. hotato checks every cited turn, quote, span and timing value against
  the call, runs a deterministic metric twice and stops (exit 2) when the
  answers differ, and reports a metric with missing inputs as INCONCLUSIVE.
  A metric that calls a model is declared `judged=True` with a pinned model
  and temperature 0 and runs only in the rubric lane (`provider: custom`).
  `hotato assert metrics` lists what was found; results appear in the text,
  JSON, HTML and Markdown reports. Guide: `docs/CUSTOM-METRICS.md`; example:
  `examples/custom-metrics/`.
- The autopilot backlog is rewritten as 38 ranked, single-line items, each
  with a stable tag, a `Done when:` check and the tests it needs, short
  enough to be a pull request title. The weekly scorecard maps each measure
  to one item by tag.
- `docs/SECURITY-PACKET.md`: one page for a security review covering the
  licence, where call data goes, build provenance, the SBOMs, the threat
  model and how to report a vulnerability.
- The Trusted Publishing workflow's build-provenance attestation now covers
  the CycloneDX SBOMs as well as the wheel and sdist, so
  `gh attestation verify` works on an SBOM file too.
- `hotato pr comment RESULT [--base FILE]`: renders one pull-request comment
  from a suite run, test run, or contract verification result. It shows the
  verdict, a table of every case that did not pass (status, case, what failed,
  the measured evidence, its files), a comparison with the base branch's
  result (fixed, newly failing, still failing, now inconclusive), and the
  paths of the Failure Records (`--records-index`) and SVG evidence cards
  (`--cards`, rendered with `hotato card`) inside the results artifact. Offline
  and deterministic; it never posts anything. See `docs/PR-COMMENT.md`.
- Root Action: every run renders that report to the new `pr-report` output.
  With `comment-pr: true` it is posted to one sticky comment, updated in place
  by a hidden marker (an existing contract-verify comment is updated, not
  duplicated; an unchanged body is not rewritten), and mirrored on the job
  summary. A fork pull request or a token without write access gets the job
  summary only, with a one-line note. The new `baseline` input takes the base
  branch's result for the comparison. `comment-pr` now applies to suite and
  test runs as well as contract runs.

### Fixed
- Delivery warnings for `--notify` and `hotato monitor` alerts show only the scheme and host of the destination; incoming-webhook URLs carry their secret in the path.
- `hotato test run` no longer accepts a quote shorter than three words as evidence for a pass.

## [1.22.0] - 2026-11-26

### Added

- `hotato monitor run --stack vapi|retell [--every 5m] [--once] [--rules F]
  [--store DIR]`: production call monitoring. Each cycle lists calls newer than
  a persisted cursor, fetches each recording, checks it with the autopsy
  engine, writes one `hotato.monitorevent.v1` file per call under
  `STORE/events/`, evaluates the rules and sends alerts. A call is scored
  once; a restart resumes from the cursor. A recording that is not downloadable
  yet is retried for a few cycles. Mono recordings need `--allow-mono` and
  report best-effort incidents with a null score.
- Alert rules (metric thresholds, incident type and severity, rate windows,
  per-rule cooldown) deliver to a Slack incoming webhook (Block Kit), PagerDuty
  Events API v2 (stable dedup key per rule and agent, resolved when the rule
  clears) and a generic JSON webhook. Destinations come from flags or
  `HOTATO_SLACK_WEBHOOK_URL`, `HOTATO_PAGERDUTY_ROUTING_KEY` and
  `HOTATO_MONITOR_WEBHOOK_URL`; nothing is sent without one.
- `hotato monitor test-alert --rules F` proves the wiring with a labelled test
  alert per rule and channel; `hotato monitor pin CALL_ID` turns a monitored
  call into a failure contract through the existing `pin` path. See
  `docs/MONITOR.md`.
- Vapi and Retell call listings now carry the agent id when the platform
  returns it (an additive `agent_id` key on list items).
- `hotato cloud`: a team web app as the optional extra `hotato[cloud]` (FastAPI, Jinja2,
  SQLAlchemy 2; SQLite by default, Postgres through `DATABASE_URL`). Accounts with
  organisations, projects, owner/member roles, invite links and per-project API tokens;
  Vapi and Retell keys stored encrypted; pages for Overview, Calls, Tests, Alerts (a rules
  editor served at `GET /api/v1/projects/{id}/rules`) and Settings. Ingest through
  `POST /api/v1/projects/{id}/testruns` and `/events` with strict schema validation.
  `hotato cloud serve`, `hotato cloud admin create-user` and `hotato cloud push` (stdlib
  only). Self-host with `docker compose -f docker-compose.cloud.yml up`; see `docs/CLOUD.md`.
  The core stays stdlib-only and never imports the app.
- `hotato test run <cases dir or file> --agent <target> [--repeat N] [--out DIR]`
  runs persona-driven simulated conversations: an LLM plays a caller toward a
  goal against a chat agent (`chat:URL` for the existing chat HTTP contract,
  `vapi:ASSISTANT_ID`, `retell:AGENT_ID`), a judge returns a typed verdict
  (pass, fail or unknown, with an exact transcript quote) per success criterion
  and forbidden behaviour, expected tool calls are checked deterministically, and
  each case repeats to give a pass rate per criterion and per case plus
  `pass_all`. Writes `testrun.json` (`hotato.testrun.v1`) and `report.html`.
  LLM providers: local Ollama (default), any OpenAI-compatible base URL,
  Anthropic, Gemini; off-box use needs `--judge-egress-opt-in` (LLM) and
  `--egress-opt-in` (agent target). A directory or a persona/goal case file
  selects this mode; `hotato.conversation-test` files behave as before.
- `hotato test new NAME` writes a starter case; `hotato test from-call
  TRANSCRIPT_OR_REPORT` turns a failed production call into a case. See
  `docs/TESTS.md`.

### Changed

- `hotato monitor`, `hotato cloud` and `hotato test` are public top-level commands: they are
  listed in `hotato --help` and recorded as public in `hotato describe`.
- The monitor's per-call `score` is the Voice Stability Score for one call (100 with no critical
  incident, otherwise 0), replacing the penalty-based number; it stays `null` on mono recordings.
- README and llms.txt lead with: hotato simulates, monitors and gates voice agents in CI; open
  source, local-first, with a hosted option.

### Fixed

- `tests/test_init_webhook.py` sends the non-ASCII Retell signature as raw bytes, so the case
  reaches the scaffolded verifier (which rejects it with 401) instead of failing in the HTTP client.

## [1.21.0] - 2026-11-26

The next release: a scenario generator, and three corrections to what the
scorer calls severe.

### Added

- Retell recent-call listing for `pull`, `sweep` and `retell health` through
  `POST /v3/list-calls` with cursor paging; `get-call` stays on v2.
- `hotato scenario generate --prompt agent.txt --out scn/` writes a scenario
  suite from an agent's system prompt. Parsing is deterministic and offline:
  thirteen capability stems ("you can ...", "your job is to ..."),
  required-data phrases ("always ask for the ..."), and refusals ("never ...")
  cross the failure taxonomy in `corpus/classes` plus the four kinds the scorer
  measures, so four capabilities against eleven modes writes 44 scenarios.

  Every id, seed and synthetic fact derives from sha256 of the normalised
  prompt and the scenario's index, so the same prompt writes a byte-identical
  suite: it diffs in review and re-derives on another machine. The suite is a
  starting point a human edits, and the tool says so in its summary, its help
  and every file's `generated_from` block -- it is not exhaustive, and passing
  it does not mean an agent is good. A prompt naming no capability exits 2 with
  advice rather than inventing one.

- `scenario validate` dispatches on a document's own `kind`, so it accepts both
  conversation-tests and generated scenarios. The kinds are disjoint; no
  existing file changes verdict.

### Changed

- `hotato patch` output: the learned-layer pointer key was renamed to
  `learned_layer_pointer`. It carries the same object (or `null`) as before;
  a reader that looked the pointer up under its previous key should read
  `learned_layer_pointer`.

- A barge-in is CRITICAL on magnitude AND the agent failing to go quiet, not
  either alone. The `or` made magnitude optional, so a 30 ms backchannel was
  rated as severe as a caller talked over for four seconds.

- Dead air is floored at the scanner's reportable-gap minimum (2.0 s) instead
  of the yield hangover (0.20 s). The yield bar answers "did the agent give way";
  borrowing it here published every sentence boundary in synthesized speech as
  an incident and buried the real ones.

- Silence means neither party was speaking. It was measured from one agent run
  to the next, counting time the CALLER was talking as silence -- which is
  precisely when an agent is right to be quiet. Where nothing follows on either
  track the silence is marked `silence_bounded: false` and severity will not
  call it critical on duration alone: the length of a tail says when someone
  stopped recording, not what the caller endured.

### Fixed

- The `[mcp]` extra now allows MCP SDK 2.x (`mcp>=1.2.0,<3`): the server is
  built on `mcp.server.mcpserver` when present and falls back to
  `mcp.server.fastmcp` on 1.x. Parity tests pass on both majors.
- The ruff check in CI passes again (import order, a lambda assignment).
- The two "never imports faster_whisper at import time" tests spawned a
  subprocess that inherited only `os.environ`, so from a source checkout the
  child raised `ModuleNotFoundError` and the assertion reported it as the
  import leak it exists to catch. They were red for a reason unrelated to what
  they test; the child now carries the parent's `sys.path`.

### Measurement

No change to the published error figures. On the 13 AMI clips: caller onset
median 20 ms error (n=13), time to yield median 80 ms (n=6). The `did_yield`
confusion matrix on that corpus is unchanged and remains 6 correct yields, 0
missed, 6 false yields, 1 correct hold -- backchannel precision is a known,
documented limit of an energy-only criterion, recorded in
`corpus/real/README.md`. A candidate fix measured this cycle was withdrawn: it
scored 13/13 on AMI but cost four missed real interruptions on the on-domain
telephony corpus, which is the wrong direction to trade.

## [1.20.0] - 2026-08-03

1.19.1 removed the VAD's tail pad from the diarized mono path, where a spike
with a *perfect* diarizer proved the error was in the re-read rather than in
the speaker labels. The same pad was on the stereo path the whole time, and it
was fabricating findings there too.

The pad answers two different questions and is only wrong for one of them.
*Is this channel active here?* is a presence question, and smoothing helps:
onset detection, input health, burst counts and the scan walk all ask it.
*When exactly did this run end?* is a boundary question, and there the pad
reports silence as speech. So the VAD now returns both tracks, presence reads
the padded one unchanged, and only the boundary signals move.

What moves is every measurement of a boundary: `talk_over_sec`,
`time_to_yield_sec`, `response_gap_sec`, `premature_start_sec`, and the
`overlap_sec` a scan candidate reports. What does not move: the VAD's activity
track itself, caller onset detection, input health and scorability, burst
counts, and which candidates a scan finds -- all verified byte-identical across
the 328 bundled channels and 338 bundled recordings.

`did_yield` is unchanged at every onset the tool itself detects, and at all 31
bundled labelled onsets, which is how it is reached in normal use. It is NOT
invariant at an arbitrary `--onset` you supply by hand: a yield that the pad
used to push past `max_search_sec` can now land inside the window, and near a
run boundary the yield point moves earlier. Where that changes the answer, the
new one is measured from where the agent's energy actually stopped.

### Fixed
- **Overlap that never happened is no longer reported.** The energy VAD keeps a
  channel marked active for `hangover_sec` after its energy drops. Between two
  words that bridges a gap, which is what it is for. After the last word it
  reports silence as speech, and the other channel's real onset lands inside it:
  when the agent stopped and the caller began `gap` seconds later, the tool
  reported exactly `hangover_sec - gap` seconds of talk-over. On synthetic audio
  containing no overlap at all, a 0.05 s gap produced 0.110 s of it and a 0.10 s
  gap produced 0.060 s.

  `VADParams.trim_tail_to_raw` keeps a second track whose runs end at their last
  frame of measured energy. Bridging is identical in both -- a bridged gap has
  energy on both sides of it by definition, so trimming a tail cannot
  re-fragment an utterance.

  Across the 177 bundled two-channel clips this removes 25.7 s of reported
  talk-over, 17.9% of the total, and 45.3% on the AMI real-audio subset. No clip
  reports more. None of it is genuine: recomputing every clip's overlap from the
  raw above-threshold frames, no clip now reports less overlap than its own
  energy shows, and every clip built around a real barge-in still reports one.

- **`response_gap` was understated by exactly one hangover**, because the
  caller's turn end was detected that much late, and `premature_start` was
  fabricated at fast turn-taking for the same reason. Measured at the frame
  index across every clip where both are derivable, the caller's turn end moves
  earlier by exactly one pad and the agent's response onset does not move at
  all.

- **A manifest pinned before this release is flagged, not silently rescored.**
  `recompute` rebuilt a pinned config with `config_from_dict`, which gives any
  key the dict omits today's default -- so a manifest pinned before this release
  came back looking pinned. Divergence is now computed on that path too, which
  is the production default.

- **The frame dump can still explain its own numbers.** It publishes both
  tracks. Re-deriving `talk_over` from the padded track alone reproduces the
  pre-1.20.0 figure rather than the reported one, which would have left the dump
  unable to account for the very numbers it exists to account for.

### Changed
- **The two thresholds that count quiet frames are restated at the point of
  use.** `yield_hangover_sec` and `turn_end_silence_sec` keep their semantic
  values and the pad is added back from the track that produced it. Hardcoding
  the sum would be correct only at the default `hangover_sec`: at 0 -- the
  documented zero-hangover mode, and what the neural backend and the diarized
  path both produce -- there is no pad to compensate and a baked-in constant
  tightens the requirement 35x, suppressing genuine yields; at 0.30 it goes the
  other way and scores yields that did not happen. Sweeping `hangover_sec`
  across 0.00 to 0.30, the minimum real silence that scores a yield is identical
  before and after this release at every value.

- **A scan candidate's `overlap_sec` is a boundary measurement and now reads the
  trimmed track**, like the scorer's `talk_over_sec`. The two are the same
  quantity and had drifted onto different tracks, so a contract pinned its bound
  from one and was then evaluated against the other -- which is how a clip with
  a genuine talk-over could pin a gate and still come back green. Which
  candidates a scan finds is a presence question and is unchanged: the candidate
  set is byte-identical across all 338 bundled recordings.

- **The talk-over severity bar moves to 0.815 s**, in
  `investigate.YIELD_TALK_OVER_CEILING_SEC` and its documented twin
  `autopsy.TALK_OVER_CRITICAL_SEC`. It grades the `overlap_sec` above, which
  lost a pad per run boundary inside the window. 0.815 is the measured optimum
  over the 119 bundled candidates carrying more than 0.6 s of overlap either
  side of the change: it preserves the above/below classification on 116,
  against 104 at the old 1.0. It is deliberately not the raw argmax -- 0.81 also
  scores 116, but only by exactly equalling a cluster of 14 candidates, which
  puts the bar where a one-frame move reclassifies all of them at once. Dead air
  is a silence duration, not an active one, and is untouched.

- **`BENCH_VERSION` 0.1 -> 0.2 and the engine identity 0.1.0 -> 0.2.0.**
  BENCH-SPEC freezes the scoring protocol and states that changing it is a new
  bench version and a new engine identity. Bench rows from before and after this
  release are not comparable and no longer claim to be.

- **The benchmark's error prose named the wrong cause for turn-end signals.** It
  said error was dominated by the VAD hangover and shrank toward one hop when
  the hangover was neutralised. That remains true of caller onset, where the
  hangover can bridge a pre-onset blip into a run long enough to pass
  `onset_min_run_sec` and move the detected onset earlier -- one AMI fixture
  carries 1.43 s of onset error at the default hangover and 0.03 s at zero for
  exactly that reason. It is no longer true of time to yield, which holds steady
  across hangover 0.00 to 0.20; what remains there is the choice of which
  silence counts as the turn end. Corrected in `docs/BENCHMARK.md`,
  `docs/BENCH-SPEC.md` and `METHODOLOGY.md`, whose end-bias bound was
  `hangover_sec` plus one hop and is now one hop.

- Set `VADParams(trim_tail_to_raw=False)` to reproduce pre-1.20.0 numbers.
  Default config hash moves from
  `12b50122dbca19194189a94b2ab6a75ba11c1a506f471c9a03b46ef70cea23c9` to
  `95bd1842a3c3804b25658997e2945cc64d6075856e4b7cdf41646e3d6fdd1972`.

### Measurement error

Signed-magnitude `|measured - rendered|`, default shipped config, AMI BYO
corpus (`corpus/real`, 13 fixtures), median / mean / worst ms:

| signal | before | after |
|---|---|---|
| caller onset | 20 / 156.9 / 1430 | 20 / 156.9 / 1430 |
| time to yield | 190 / 578.3 / 2270 | 80 / 540.0 / 2270 |

Caller onset is a presence signal and does not move at all. The turn-end
median improves by more than half a pad; the worst case is unchanged and is
scorer-versus-label disagreement about which silence ends the turn, not a
hangover effect. Two rows get worse (`ami-en2002b-take-1069` 630 -> 780 ms,
`ami-en2002b-take-0913` 70 -> 80 ms).

Confusion matrix, unchanged by this release: correct_yield 6, missed_yield 0,
false_yield 6, correct_hold 1. The timings moved; nothing was classified
differently.

## [1.19.1] - 2026-07-31

Everything below was prepared as 1.19.0. That tag was cut but never
published: its tree still carried Atlas reproduction records minted by
1.18.1, and the publish workflow's reproduction gate refused it. The
records are re-minted here. No 1.19.0 artifact was ever distributed, so
1.19.1 is the first release carrying this work.

### Added
- **`hotato check` is the front door.** `autopsy` signals that something died,
  and developers do not autopsy their code -- they check it. The verb someone
  reaches for when they want to know whether the thing they just built is
  alright is `check`, and that is what the first line of `--help` teaches now:

      hotato check ./call.wav

  It is a second spelling, not a second command: both resolve to one parser,
  one exit-code table, one help line. Every existing script, doc and habit
  keeps working, exactly as the pre-1.17 spellings did when the lab surface
  landed. The surface tests gain the invariant that makes that true rather
  than incidental -- a public alias must be registered, and must share the help
  line its canonical spelling owns, so a future alias cannot quietly become an
  unlisted second command. `autopsy` remains canonical and is not deprecated.

### Fixed
- **Single-channel recordings no longer inflate talk-over.** The diarized mono
  path masked the audio by each speaker's frames and re-ran the energy VAD over
  the result, which overstated sub-second talk_over by 0.1-0.36s and could
  bridge a backchannel gap and flip `did_yield`. The spike that found it used a
  *perfect* diarizer, so no amount of diarizer quality removed it: the error
  was in the re-read, not in the speaker labels.

  Both terms of that error are deterministic, so they invert. The VAD's 0.15s
  hangover extends every run's tail, and a 20ms window on a 10ms hop lights the
  frame before an active one. The path now disables the hangover (a diarizer
  timeline is already truth, so bridging gaps between words is unwanted),
  shrinks each run's start by exactly one frame, and synthesizes a carrier in
  the compensated frames instead of masking real audio. The vendored engine
  reads that timeline back unchanged. There is still exactly one scoring
  implementation and no fork of the engine.

### Changed
- **The docs name the category a developer actually searches, and answer the
  mono objection.** "Observability" is Langfuse's and Helicone's term; the job
  this is hired for is a regression check that fails CI before a bad call
  ships, so the docs say regression tests and call health.

  "I only have a mixed recording, so this probably cannot work" was the
  likeliest reason to bounce, and no surface answered it -- while the tool had
  always handled it correctly. A mono file exits 0, returns a report, and
  prints its own scope line naming what one channel can and cannot measure. So
  the fix was words, not code: the README fold and both `llms.txt` copies now
  say a recording of any shape is accepted, each keeping the boundary attached.
  A mixed channel measures silence timing and says so; barge-in and talk-over
  need the parties on separate channels. No surface claims mono measures
  barge-in.

## [1.18.1] - 2026-07-29

### Fixed
- **A slow-starting event loop no longer refuses the LiveKit connect.** The RTC
  driver started its loop thread and set the ready flag from the thread body,
  before `run_forever()`. A thread scheduled late therefore released
  `connect()` against a loop that was not running yet, and the submit path
  refused it outright: "LiveKit connect refused because the event loop is
  stopped". Readiness is signalled with `loop.call_soon(ready.set)` now, which
  cannot fire until the loop is actually running, so a slow start costs latency
  instead of an error. The regression test forces the race by delaying
  `run_forever()` past the point where the old code released the caller.

## [1.18.0] - 2026-07-29

### Changed
- **Every artifact hotato writes now uses one palette.** The report, the
  shareable card, the failure record, the counterexample card, the gauntlet
  badge, the load-test page, the suite report and the served console each
  carried their own colours -- five separate copies of a warm charcoal theme,
  plus one renderer that shipped browser defaults. They all read
  `src/hotato/theme.py` now: neutral surfaces, ember for the brand, and colour
  that carries meaning (green passed, red failed, yellow open, blue
  informational). Every text pair in the new palette clears 4.5:1, which two
  did not before: the gauntlet badge's score ink sat at 2.73:1 and the
  counterexample fingerprint at 4.17:1.
- **The copy answers to a first read.** Every user-facing line in the README,
  the docs, `llms.txt` and the strings the CLI prints was read cold by someone
  who had never seen hotato, and rewritten where it assumed context the reader
  does not have: terms used before they were defined, claims that described a
  mechanism instead of what the reader gets, and a stability statement that
  existed in three different wordings across the CLI, the README and the site.
  The structure is unchanged -- no page gained a line.
- The banner, the social preview, the README screenshot and the committed
  sample reports were re-rendered from their own generators, so what a visitor
  sees on GitHub and PyPI is what the tool produces today. `render_banner.py`
  now builds the social card as well, and `render_funnel.py` writes the `.png`
  its own README always said it did.

### Fixed
- `docs/SELF-HOST.md` no longer compares the self-hosted store to a managed
  cloud that does not exist. It states the property directly, and its test now
  asserts that property rather than one phrase.

## [1.17.1] - 2026-07-28

### Fixed
- **Twilio setup no longer points at a verb that cannot do it.** The
  dual-channel instructions listed `<Record recordingChannels="dual">`
  alongside the two paths that work. Twilio's `<Record>` verb has no such
  attribute and records one channel only, so following that line produced a
  mono file that then failed the `RequestedChannels=2` fetch -- and the
  failure message repeated the same instruction. `<Dial
  record="record-from-answer-dual">` and REST `RecordingChannels=dual` are
  what the docs support, and they are what hotato now says.
- **`--since` covers the window it names on Twilio.** The recordings lister
  sent `DateCreatedAfter`, which Twilio does not document and therefore
  ignores; the account returned its newest `PageSize` recordings and the
  client-side cutoff then trimmed them, so a busy week silently came back as
  a slice of itself. It sends the documented `DateCreated>` filter now.
- **The Twilio channel rows say what Twilio says.** Two-party recordings are
  stored dual-channel by default -- `RequestedChannels=2` returns per-leg
  audio without a creation-time opt-in -- and conference recordings are not
  per-party: channel 0 is the first participant that joined with recording
  enabled and channel 1 mixes everyone else, which is two channels without
  two parties. `docs/ADAPTER-STATUS.md` also notes the account settings
  (Encryption with Public Key, External Storage) that return mono anyway.
- **Retell's published lister is on the record.** `docs/ADAPTER-STATUS.md`
  carried "none confirmed" for Retell list-calls; Retell documents
  `POST /v3/list-calls`. The row names the endpoint and points at #58, which
  tracks wiring it.

Every adapter row was re-verified against the vendor's current public API
documentation on 2026-07-28. Vapi and Pipecat needed no change.

## [1.17.0] - 2026-07-28

### Fixed
- **`pip install 'hotato[mcp]'` works again.** The MCP extra was pinned
  `mcp>=1.2.0` with no ceiling, so a fresh install resolved mcp 2.0.0, which
  removed `mcp.server.fastmcp` -- `hotato-mcp` then exited reporting the SDK
  was not installed while it was. The extra now reads `mcp>=1.2.0,<2`, the
  range whose API the server consumes, in both `[mcp]` and `[all]`. The
  parity tests skip on `mcp.server.fastmcp` rather than on `import mcp`, so
  an SDK shape change reads as a skip with a reason instead of a SystemExit.
- **`hotato describe` starts an agent where the docs start a human.** Its
  `core_loop` rendered the five deep-toolkit commands, not the funnel the
  README, `--help` and `llms.txt` all document. `core_loop` is now the
  first-run funnel (autopsy -> scan -> `<stack>` health -> pin -> prove) and
  the longer first-touch-to-CI-gate path is published beside it as
  `deep_loop`, each under its own heading in the text render.
- **A stalled `ffmpeg` can no longer hang an autopsy.** Converting a
  non-WAV input now runs under a size-scaled ceiling (60s floor, 900s cap),
  and a timeout raises the same refusal an undecodable file does (exit 2)
  instead of blocking forever.
- **Report byte-stability documented as it behaves.** The autopsy page
  carries the source file's name, so the same recording under two names
  renders two pages at one content-addressed path; the docstring said the
  bytes were stable across runs without that qualification.


### Added
- **`hotato lab` -- the deep toolkit gets its own front door.** The
  top-level `--help` now shows only the public surface (`autopsy`, `scan`,
  `pin`, `prove`, `connect`, the five `<stack> health` commands, `start`,
  `demo`, `doctor`, `console`, `production`, `serve`, `contract`,
  `describe`); every other command lives under `hotato lab <cmd>`, and
  `hotato lab --help` lists each one with its one-line description. One
  registration layer (`_SurfaceRouter`) decides visibility: a lab command
  registers exactly as before -- same name, same parser, same behavior --
  but without a parent help line, so every pre-1.17 top-level spelling
  keeps working unchanged as a compat alias, and the `lab` prefix is pure
  argv dispatch onto the same parser. The stability statement (public
  commands durable; lab evolves faster; old spellings keep working)
  renders in the `--help` epilog tail, `hotato lab --help`, README,
  CONTRIBUTING (with the monthly-stable release cadence), and the
  `describe` manifest.
- **`hotato describe` records both spellings per command.** Every
  top-level manifest entry now carries `surface` (`public` or `lab`), its
  `canonical` spelling, and `compat_alias` (the still-working pre-1.17
  top-level name; `null` for public commands), plus a top-level
  `stability` field. The text rendering shows lab commands under
  `hotato lab ...` with the alias beside them. Exit codes, args, and the
  command set itself are unchanged.
- **`docs/EVIDENCE-CONTRACT.md` -- the four-tier evidence policy, stated
  once.** Tier 1 dual-channel audio (deterministic, the only
  verdict-eligible tier), tier 2 mono plus provider metadata (attributable
  findings, each carrying its source's declared authority), tier 3 raw
  mixed mono (symptom detection with a measured confidence), tier 4
  insufficient evidence (refused, exit 2, with the remediation). README,
  AUTOPSY.md, the trust docs, and the docs index link to it instead of
  restating it; `tests/test_evidence_contract.py` holds the page and its
  referencing surfaces in lockstep.

### Changed
- **docs index restructured to the loop.** `docs/README.md` now leads with
  the loop (autopsy -> scan -> pin -> prove -> `<stack> health`), then
  continuous use, then a Lab section grouping the moved commands' docs.
  Every doc stays listed.
- **Superlative sweep.** Unsupported superlatives replaced with measured
  framing: the README say-do bullet now reads "a bug that fires actions
  the caller canceled", and `docs/STARTER.md` opens with what the one
  command does.

## [1.16.0] - 2026-07-24

### Added
- **`hotato vapi|retell|bland|synthflow|millis health` -- one command from
  API key to the fleet health report.** Thin entries over ONE
  implementation: list your recent calls on the platform, download each
  recording with the existing pull machinery (the same adapters, the same
  credential resolution -- an explicit `--api-key`, then the `hotato
  connect` store, then the stack's env var: `VAPI_API_KEY` /
  `RETELL_API_KEY` / `BLAND_API_KEY` / `SYNTHFLOW_API_KEY` /
  `MILLIS_API_KEY`), check every one through the folder aggregate, and
  print the health output led by the Voice Stability Score. You never
  touch a WAV. Flags: `--last WINDOW` (default 7d), `--limit N` (default
  100), `--dir PATH` (download dir, default `hotato-output/<stack>-calls`),
  `--output PATH` (an extra copy of the HTML report), `--call-id ID`
  (repeatable; required for Retell, whose list-recent-calls endpoint is
  unconfirmed -- hotato never guesses one), `--format text|json`. A
  missing key is one actionable line; a window with no calls, an
  all-fetch-failed pull, or zero analyzable calls refuses with the reason
  (exit 2). Bland, Synthflow, and Millis export one mixed channel, so
  each of their calls runs the measured-confidence mono path with its
  scope line stated once per run, and their reports carry the best-effort
  mono observations block without a stability score. Zero new
  platform-API logic anywhere; the analysis runs on this machine and
  recordings go nowhere else. See `docs/AUTOPSY.md`.
- **Voice Stability Score -- dual-channel denominator, sample size, and
  policy sha.** The folder health surfaces (`hotato scan DIR` and the
  platform health commands, CLI text and HTML report) lead with `Voice
  Stability Score: NN/100`, where NN is `round(share x 100)` over
  **dual-channel deterministic-timing calls ONLY** -- a mono call never
  enters the rate. The machine field is `critical_free_call_rate`. The
  share line prints directly beneath the score as the formula (with a
  one-line "How this is calculated" note in the report pointing at it),
  the eligible sample size and the analysis-policy sha print beside the
  score, and a `SMALL SAMPLE` label renders under 20 dual-channel calls.
  Mono-analyzed calls report into a separate **Best-effort mono
  observations** block with their own counts and an authority label. No
  weights, no other arithmetic, no blended composite anywhere; with zero
  dual-channel calls no score renders and the report states why (zero
  analyzable calls still refuse with the reason instead of reporting
  over 0/0).
- **Evidence coverage block.** Every folder health surface (CLI text and
  HTML) lists per-lane measured counts from what the run actually had:
  dual-channel timing, mono best-effort, refused with reasons. A lane
  whose evidence was absent from the run never renders as assessed.
- **Recurrence states.** When stored summary envelopes for the same
  directory exist, `hotato scan DIR` and the platform health commands
  print a recurrence line for every incident kind measured in both the
  current run and prior runs, each carrying a measured state: `observed`
  (1-2 calls with the kind across this run plus the stored window),
  `RECURRING` (3+), `RECURRING, LOW SAMPLE` (3+ but under 20 eligible
  dual-channel calls), `ELEVATED` (20+ eligible dual-channel calls in
  both compared runs, same policy and coverage, and Wilson 95% intervals
  on the kind's per-call rate that do not overlap -- the repository's
  existing Wilson helper). Lines keep the counts and each prior run's
  stored `recorded_at` dates, derive only from the stored envelopes --
  measured facts, never extrapolation -- so the same directory and the
  same store always print the same lines. The run-over-run trend strip
  is unchanged beside them.
- **`hotato scan <directory>` -- the folder health report.** `hotato scan`
  now also takes a directory and runs the autopsy engine over every
  recording in it (stereo through the existing deterministic scanner, mono
  best-effort with measured confidences; an unreadable file is listed as
  refused with its reason, never skipped silently). The headline is a
  measured share -- "N of M dual-channel calls had no critical incidents
  (X%)" -- never
  a blended 0-100 quality score, beside a per-category breakdown with worst
  measured magnitudes and a worst-calls ranking whose rows link to per-call
  autopsy reports generated alongside. Outputs are content-addressed and
  deterministic (same directory + same flags = byte-identical CLI text and
  HTML), with a machine-readable summary envelope (`scan-<id>.json`) next
  to the report; prior envelopes for the same directory render a
  run-over-run trend strip, each prior run under its stored `recorded_at`
  provenance. est. cost totals render only under `--cost-config`. Every
  existing `hotato scan --stereo` invocation form is byte-identical to
  before (pinned by test).
- **`hotato pin <autopsy-ref>` -- the graduation bridge.** One autopsy
  incident (`apx-<12hex>#<rank>`, or `apx-<12hex>` for the call's top
  critical) becomes a portable `.hotato` failure contract through the
  existing `contract create` machinery -- no new minting logic. Resolution
  is offline from the persisted autopsy envelope (`autopsy-<id>.json`,
  which `hotato autopsy` and the folder scan now write next to the HTML,
  content-addressed and deterministic, measured facts only); before
  delegating, pin re-hashes the source recording and refuses when the
  current bytes no longer match the pinned id. BARGE-IN and TALK-OVER map
  to the contract's expect decision (default yield; `--expect hold` stays
  the human's override); a mono-derived incident refuses because contracts
  require the two-channel deterministic path, and DEAD AIR / LATENCY SPIKE
  / ECHO SUSPECTED refuse with the reason (no yield/hold floor-holding
  decision to pin). Every refusal exits 2 with the reason and leaves no
  artifact; success prints the bundle dir and the
  `hotato prove --contracts` step.

### Changed
- **The front door: README and top-level `--help` lead with the promise
  and the first-run funnel.** The README's first screenful is the promise
  ("Find what broke in your agent calls. Pin it so it never ships again."),
  the two commands that deliver it (`hotato vapi health`, `hotato autopsy
  ./call.wav`), the five platforms that ship (`vapi` / `retell` / `bland` /
  `synthflow` / `millis`, plus local audio), what it finds, and per-platform
  quickstarts (Retell's `--call-id` requirement stated where its quickstart
  appears). The loop, comparison, and onramp detail lives on in
  `docs/LIFECYCLE.md`, `docs/COMPARE.md`, `docs/GETTING-STARTED.md`, and
  `docs/CONNECT.md`, linked from the README's Go deeper section. `hotato
  --help` now opens with the same funnel (START HERE: `autopsy`, `scan`,
  `vapi health`, `pin`, `prove`) and groups the command directory into
  Start here / Continuous use (`health`, `console`, `production`, `serve`)
  / CI and checks (`prove`, `contract`, `suite`, `verify`, `gauntlet`),
  with everything else staying listed and callable. The one-line
  description on every public surface (PyPI summary, `server.json`,
  `CITATION.cff`, `llms.txt`, the package docstring) carries the same
  promise, held in lockstep by `tests/test_positioning_lockstep.py` and
  `scripts/check_public_surfaces.py`. Command names, schema names, and doc
  filenames are unchanged; prose describes a pinned incident as a failure
  check and `prove` as the CI check.
- **"Could not tell at all" now exits non-zero on every lane.** Exit codes
  tighten toward red, mirroring `prove`'s inconclusive-never-green: a
  `hotato run --scenarios/--audio` battery whose every event is not scorable
  (a wrong `--audio` path, un-fetched CI artifacts) exits 2, and a
  `--scenarios` directory with zero scenario files is refused (exit 2) instead
  of scoring "0/0 events pass"; `hotato pull --score` exits 2 when not one
  pulled recording produced a scorable event; `hotato drive` maps a fresh call
  with no scorable moment to exit 2 (unusable fresh evidence, still red),
  keeping exit 1 for a scored invariant FAIL; and `hotato pull` / `hotato
  sweep` exit 2 when every listed recording failed to fetch -- an outage, not
  a completed pull. A run with at least one scored result keeps its scored
  verdict semantics: not-scorable events and per-file skips beside scored
  results are reported per item and do not flip a scored exit code. CI that
  read an all-unscorable battery or a total-fetch-failure pull as exit 0 now
  sees red -- that signal is the point. The MCP `run` tool surfaces the same
  battery case as its structured `not_scorable` error.
- **A judge that could not judge gates.** A judge response that never parses
  into a categorical verdict even after the repair retry (an empty or garbage
  body -- a dying backend's 200) is now a judge `ERROR`, never an
  "inconclusive" abstention vote; `INCONCLUSIVE` is reserved for a well-formed
  abstention the model returned. Under `--gate` / `--gate-judge` a
  rubric FAIL exits 1 and a judge ERROR with no rubric FAIL exits 2 (the
  refuse convention), so exit-code-only CI separates "fix the agent" from
  "fix the judge". Ungated runs stay advisory (exit 0) with the ERROR
  reported.
- **Naming honesty in the workspace: "Suite health", and a nav that reads as
  one product.** The serve view that renders CI-suite history from the fleet
  registry -- ingest volume, evaluated coverage, per-dimension failure rate
  over time -- is now labeled **Suite health** everywhere it surfaces (page
  title, heading, nav, docs, and the JSON mirror's `view: "suite_health"`);
  "production" in the console means live call sessions, one coherent
  picture. The `/health` route keeps working (as does `/production`). The
  nav now reads Calls · Suite health · Failure clusters · Failure records ·
  Release readiness, with the scenario matrix as a drill-in from Release
  readiness.

### Added
- **`hotato autopsy <recording>`: the zero-config forensics front door.** Drop
  one call recording in and get the incident list out -- BARGE-IN, TALK-OVER,
  DEAD AIR, LATENCY SPIKE -- each with a timestamp, the measured magnitudes,
  and the scanner's plain-English sentence, plus ONE self-contained HTML
  report (per-channel waveform with a labeled marker per incident, then a
  card per incident) written to a content-addressed path under
  `hotato-output/`. A two-channel recording runs the existing deterministic
  whole-call scanner unchanged: same file in, byte-identical CLI text and
  report out, every run. A mono recording is analyzed best-effort with the
  same energy VAD: silence-timing findings (dead air, latency gaps) each
  carry a measured confidence with its derivation printed beside it, and the
  one-line functional scope states that talk-over/barge-in attribution comes
  from a two-channel export -- nothing guessed, no confidence invented, and
  the stricter commands (`run`/`scan`/`trust`/contracts) keep refusing mono.
  WAV reads natively; mp3/m4a convert through ffmpeg when on PATH (a one-line
  actionable message when absent); an unreadable input is refused with the
  reason (exit 2). The autopsy id is content-derived (`apx-` + 12 hex of
  sha256 of the file bytes) and each incident is addressed `<id>#<rank>` --
  printed on the `pin:` line. `est. cost` lines render ONLY with
  `--cost-config` (your own per-incident figures; no default dollar amount
  exists anywhere). `hotato autopsy` with no arguments prints the quick
  start on the bundled examples; `examples/autopsy/` ships three
  deterministic rendered example calls (seeded renderer, seed = sha256(id)),
  one per pattern: barge-in-say-do, latency-dead-air, talk-over. See
  `docs/AUTOPSY.md`.
- **`hotato console` + `/calls`: the daily surface over scored production
  calls.** `hotato console --production-db DB` is serve + the production
  evidence database + the score-on-arrival worker in one command, one process,
  one browser tab, opening on the new `/calls` view (every serve flag and
  behavior -- loopback bind, bearer-token auth, append-only audit -- is
  identical, and every `hotato serve` flag keeps working). `/calls` is a
  browsable feed of the derived score sidecar joined read-only with the
  session metadata: evidence time and arrival stamp (each labeled with its
  clock), evidence-derived duration, session state, score state, the worst
  dimension with the measured failure-reason sentence, per-call hop-latency
  p50/p95 with the declared authorities behind it, and evidence-lane
  completeness. `SCORED`, `NOT_SCORABLE` (with its reason), and `ERROR` are
  first-class rows -- a refusal or crash is shown, never hidden and never
  rendered as OK. Filters (session state, scorability, since/until window)
  are query params; pagination is keyset from the first page (no OFFSET); a
  trends strip reports volume, the score-state split, the candidate-moment
  share, and per-kind hop-latency p50/p95 over the filtered window (kinds are
  never pooled into one number). `/calls/<id>` renders one call: per-dimension
  observations (never blended), the ranked candidate moments with their
  measured magnitudes and plain-English timing sentences, the timing
  waterfall with derived-vs-event-reported values kept apart, every hop row
  with its declared authority, scorer version + config hash, the session's
  evidence lanes, and the local audio path exactly as the evidence recorded
  it. Both views have `?format=json` mirrors built from the same model; the
  feed's mirror carries an ETag, answers a matching `If-None-Match` with a
  body-less 304, and the page's small inline script polls it every few
  seconds to show "updated Ns ago" and re-render rows only on change -- no
  external code, and the page is complete as served with JavaScript off.
- **`hotato serve --score-production`: score-on-arrival for the production
  evidence plane.** A background worker in the serve process polls the
  evidence database (read-only, `mode=ro`) for sessions reaching
  `COMPLETE`/`QUIESCENT` and scores each one -- one at a time -- with the
  deterministic scorer over the session's recorded two-channel audio, writing
  durable records to a `console.sqlite3` sidecar beside the evidence
  database: per-dimension observations (never blended), ranked candidate
  moments, one measured failure-reason sentence, and timing derived from
  evidence event timestamps (per-hop latency keeps the reporting event's
  declared authority; turn spans and end-to-end are labeled
  `derived:event_timestamps`). Refusal is a first-class `NOT_SCORABLE` record
  with its reason; a scorer crash or persist failure on one session becomes a
  visible `ERROR` record -- never a silent skip, never a claimed score before
  the sidecar write commits -- and the worker continues to the next session.
  The sidecar is derived data with a versioned schema: `--rebuild-scores`
  regenerates it entirely from the evidence database and exits, and the same
  evidence database always rebuilds to identical content. Bind, auth, and the
  server's read-only route surface are unchanged.
- **`--junit` on `hotato suite run` and `hotato prove`.** Both commands also
  write a JUnit XML report any standard CI test widget ingests, mirroring
  each command's existing grouping: one `<testsuite>` per dimension (suite
  run) or per evidence lane (prove), one `<testcase>` per test or lane. A
  scored FAIL is a `<failure>` carrying the measured reason; an INCONCLUSIVE
  dimension, a `SIMULATOR_INVALID` run, or a refused/inconclusive lane is an
  `<error>` with the refusal reason preserved -- never a `<failure>` and
  never a silent pass, so the dashboard shows red exactly when the exit code
  gates. The XML carries no timestamp and renders byte-identically on a
  repeat run.
- **`hotato candidate`: a measured candidate-identity binding.** `candidate
  hash --provider vapi --assistant <id>` fetches the candidate's configuration,
  canonicalizes it (dropping volatile fields like ids and timestamps), and
  prints a deterministic content hash to pass to `prove --candidate-config-hash`.
  `candidate verify --expect <hash>` re-fetches after the run and refuses
  (exit 1) if the configuration drifted, so a Candidate Revision proof cannot
  survive a swapped candidate. This makes the strongest proof scope produced by
  a drift-checked flow rather than an operator-asserted string; the hash
  is a measured binding of the configuration, not authentication of the runner.
- **Pin-to-contract from the per-call view -- the console closes the loop.**
  Every top-ranked candidate moment on a SCORED call at `/calls/<id>` now
  carries a pin form (plain HTML POST, works with JavaScript off; with it
  on, the result shows inline): choose expect-yield or expect-hold and the
  new `POST /calls/<id>/pin` route mints a portable `.hotato` failure
  contract from that exact moment by delegating to the existing fleet
  machinery (`FleetAPI.contract_from_candidate` -- human label, sealed
  bundle, and registry registration in one atomic step, under agent id
  `production`). Refusals mirror the CLI, fail closed: a NOT_SCORABLE/ERROR
  call, a bad candidate reference, a stale page (the form binds the score's
  `evidence_sha256`), a recording that changed on disk (the re-scan must
  reproduce the pinned moment's onset), or a trust-preflight refusal each
  answer 4xx with the reason and leave no artifact. This is serve's one
  write route, and it is fenced accordingly: the same bearer/cookie auth as
  every view, a `SameSite=Strict` session cookie, a same-origin
  `Origin`/`Referer` check on cookie-authenticated POSTs (a forged
  cross-site form is 403 before any handler runs), and one append-only
  audit line per attempt, accepted or refused. The `/calls` feed header now
  shows **"N contracts protecting this agent"**, counted from the fleet
  registry's contracts table for the workspace, so every pin visibly grows
  the net. Success shows the contract id, the bundle path, and the exact
  `hotato contract verify` command that proves it.
- **The per-call view surfaces the regression-export path.** Where a call's
  session has finalized (`COMPLETE`/`DEGRADED` -- the states
  `hotato production export-regression` accepts), `/calls/<id>` and its JSON
  mirror carry the exact `hotato production export-regression <id> --out DIR
  --db FILE` command for that session, wired to the existing export path.

## [1.15.1] - 2026-07-22

### Changed
- **`hotato prove` states its claim scope.** The proof envelope gains
  `claim_scope` (captured_evidence, test_suite, candidate_revision,
  deployed_revision) and `evidence_authority`, and the renderer headlines the
  scope. A contracts-only run reads **Captured Evidence**, not a "release
  proof"; a before/after run reaches **Candidate Revision** only when the caller
  binds the candidate identity with `--candidate-config-hash` and `--provider`
  (and `--deployment-id` for a deployed revision). The proof never claims more
  than its lanes support. No new scoring engine; this is a calibration.
- **Corrected three overclaims on the public surfaces.** The package
  description drops "everything you use a hosted platform for" (the public
  package has no dataset/prompt management, hosted execution, or team
  collaboration). The product one-liner is a capability, not an automatic
  guarantee. `docs/COMPARE.md` replaces the caricature of hosted platforms with
  an honest property-by-property table that names where a managed platform is
  the stronger fit.

## [1.15.0] - 2026-07-22

### Added
- **`hotato prove`: one command, one release proof.** Composes the evidence
  lanes you already ran into a single fail-closed verdict with a portable
  receipt: `--contracts` re-scores contracts through contract verify's own
  logic, `--suite` runs a conversation-test suite, `--before/--after` scores
  the battery rollup through `hotato verify` (with its min-n refusal), and
  `--gauntlet` runs the bundled stress suite. It adds no new scoring engine.
  Overall is pass only when every activated lane passed; any failure fails the
  proof, and a lane that could not support its claim is inconclusive and exits
  non-zero, so CI never reads "could not tell" as green. Writes
  `proof.json` (schema `hotato.proof.v1`) plus `proof.md`: verdicts, counts,
  relative names, and sha256 digests only, with a content address that
  regenerates identically under a pinned `SOURCE_DATE_EPOCH`.
- **`docs/LIFECYCLE.md`: the whole loop on one page.** Observe, catch, pin,
  test, prove, and the production edge that feeds the next loop, with every
  command mapped to its step.

### Changed
- **The story is the loop.** README, the docs index, and `docs/COMPARE.md` are
  restructured around one sentence: every production failure becomes a portable
  test, every candidate runs against it, and every release carries evidence.
  The comparison page now walks the lifecycle side by side with hosted
  platforms and states the three structural differences (free at any scale,
  verdicts reproducible enough to gate a build, data that stays yours).
- **Concrete positioning.** Every surface leads with "Local-first testing and
  observability for AI agents"; the positioning-lockstep test enforces the new
  line and retires the vague platform noun.

## [1.14.0] - 2026-07-21

### Changed
- **Repositioned as the local-first AI engineering platform.** hotato is now
  described as one platform to trace, evaluate, test, and gate any AI agent on
  your machine, over four planes (Observe / Evaluate / Test / Gate), all shipped
  in 1.13.0. The turn-taking wedge stays the on-ramp and leads the demo. The
  README, PyPI long-description, `llms` surfaces, CLI description, first-run
  screen, `AGENTS.md`, and package metadata carry the platform identity; the
  copy leads with the upside (free at any scale, byte-reproducible, local) and a
  direct head-to-head with hosted platforms.
- **The bundled missed-interruption demo is an audible barge-in.** The `fd-01`
  demo clip is a deterministically-synthesized two-channel barge-in in which the
  caller takes the floor at 2.0s and the agent talks over them for a measured
  2.65s (2.66s at the CLI display). It is labeled as a synthesized fixture, and
  the demo report, SDK fixtures, and docs report the same measured numbers.

### Added
- **Six corpus fixtures and conformance checks** (community-requested, each
  deterministic and built on the existing corpus and say-do infrastructure):
  - `leading-edge-onset`: a dropped-leading-audio class where the caller onset
    is a short leading burst at the interruption boundary.
  - `structured-utterance`: digit-string and email cadences where an intra-item
    pause must not be read as the end of the turn.
  - `browser-telephony-parity`: one scenario, two renders (a clean browser leg
    and a silence-gapped telephony leg) for a parity assertion.
  - `interrupted-tool-call`: a say-do fixture bundle (clean-cancel, double-fire,
    zombie) for the duplicate-or-discarded side-effect class.
  - `hotato.dtmf_conformance`: a pure-stdlib Goertzel check that a claimed DTMF
    "sent" is audibly present in the delivered audio at the claimed time.
  - `docs/RFC-ROLEPLAY-FIXTURES.md`: the share-safe role-play fixture recipe.

### Fixed
- **`run --stereo` no longer fabricates a FAIL on byte-identical channels.** A
  recording whose two channels carry the same signal now routes through the same
  **NOT SCORABLE** refusal (exit 2) that `trust` and `investigate` use, before
  any timing number is emitted. Eligible recordings stay byte-identical.
- **The transcript scorer refuses adversarial timestamps up front.** A negative
  timestamp (which indexed before frame 0 and crashed the scorer) and a mistyped
  huge `end` (e.g. `50000`s, which built an unbounded per-hop timeline) now each
  return a clean usage error (exit 2) instead of a traceback or a runaway
  allocation.
- **`investigate label --expect yield` on a talk-over catch gates red, as the
  docs promise.** A caught talk-over above the 1.0s prompt-yield ceiling
  auto-pins `max_talk_over_sec`, so the contract fails the build (exit 1) on the
  captured magnitude; prompt-scale yields stay green, and an explicit
  `--max-talk-over` still wins.
- **`init --auto` prints a verify command that works on its own scaffold.** The
  suggested next command is now the same shell-guarded no-op the generated CI job
  runs, so it succeeds on a freshly scaffolded, empty contracts directory.

## [1.13.0] - 2026-07-21

### Added
- **`hotato observe`: local-first LLM observability.** A command group that
  offers the value of hosted observability tools with nothing leaving your
  machine. `observe capture -- <command>` runs any OpenTelemetry-emitting
  process with export wired to a local file sink, then ingests and summarizes
  its spans offline. `observe cost` rolls up token usage per model from an
  ingested trace and estimates USD from a local price table (tokens are facts;
  a field no span reported is "not captured", never 0; USD is a labeled estimate
  from your table). `observe percentiles DIR` and `observe report DIR` compute
  p50/p90/p99 latency and render a self-contained dashboard across a corpus of
  traces; uncaptured hops are excluded with a shown count, never zeroed.
- **`hotato contract verify --pr-comment`: a visual PR comment.** Renders the
  gate verdict, the caught moment, the measured number, and a deterministic
  caller/agent barge-in timeline as Markdown for a pull-request comment. The
  Action posts or updates one comment when a token is present; fail-open, so a
  comment problem never changes the verify exit code.

### Added
- **`hotato gauntlet`: a bundled turn-taking stress suite + a shareable badge.**
  Ten standardized, seeded, byte-reproducible stress cases (hard barge-in,
  backchannel-not-a-floor-take, filler-start interruption, urgent correction,
  telephony 8kHz, sustained talk-over, agent-audio-bleed, rapid turn-taking, and
  two seeded robustness variants) scored over the packaged reference recordings.
  `hotato gauntlet badge` renders a self-contained "Gauntlet N/10" SVG derived
  from a real run. Scores the bundled deterministic stimulus.
- **`hotato init --auto`: zero-config onboarding.** Detects the voice-agent
  framework from the project's dependencies, locates candidate recordings, and
  scaffolds the config and CI gate pre-filled for the detected framework. Read
  only; refuses cleanly with the manual path when nothing is detected.

### Fixed
- **The failure card heroes the measured number, never `?s`.** A yield contract
  the agent failed by never yielding has `seconds_to_yield` null by definition;
  the share card now leads with the measured talk-over and states plainly that
  the agent never yielded, instead of rendering a meaningless `?s` on the most
  shared asset.
- **`hotato investigate` headlines the most story-worthy catch.** Candidate
  salience is not comparable across kinds (seconds of acoustic overlap vs
  seconds of dead air), so a passive end-of-call trailing silence could
  out-rank a real missed barge-in and headline a non-story. The headline now
  leads by the canonical kind severity, so the agent talking over or stepping
  on the caller leads over a trailing gap. The full candidate list and every
  reference keep their salience order.

## [1.12.1] - 2026-07-21

### Changed
- **Positioning copy across README, PyPI, and llms.txt** now leads with
  deterministic regression testing for voice and chat agents, organizes the
  capability surface into the Catch, Exercise, Decide, and Gate workflows, adds
  the proof strip (byte-reproducible verdicts, content-addressed contracts,
  git-bisect predicates, agent-native over local MCP), and states contract
  verification in Captured-Evidence terms (a contract preserves the captured
  failure and re-measures it under the pinned policy). No code changes.

## [1.12.0] - 2026-07-21

### Added
- **Compliance assertion packs + the `order` kind.** Curated, deterministic
  assertion packs (`hotato assert packs`, `hotato assert run --pack NAME`):
  required-disclosure, prohibited-language, pii-leak, and
  identity-verification-order, built only from deterministic kinds. Adds a new
  `order` kind (the first transcript turn matching `before` must precede the
  first matching `after`). These are configurable transcript checks, not a
  certification.
- **Scenario variables and branches.** `scenario.v1` gains `variables:`
  (templated `{name}` substitution into caller lines) and `branches:` (a node
  graph whose every root-to-leaf path is deterministically enumerated), both
  expanding into the existing `simulate --matrix` runner with stable derived
  seeds. Cycles, unknown nodes, and unbound variables are refused.
- **Cross-run failure clustering (`hotato diagnose --fleet DIR`).** Scans a
  folder of run and investigate results, fingerprints each failure
  deterministically (dimension, direction, magnitude bucket, config hash when
  present), and groups them into clusters ranked by count with member
  references. Text and JSON; a malformed envelope is refused, never a crash.
- **Composite and conditional assertions (`formula`, `when:`).** A `formula`
  assertion combines other named assertions' results with `and`/`or`/`not`,
  parentheses, and a weighted-sum threshold form, parsed without `eval()`. Any
  assertion may carry a `when:` precondition that skips it (INCONCLUSIVE) unless
  the referenced assertions passed. Unknown names, self-references, and cycles
  are refused up front; a referenced INCONCLUSIVE propagates, never a guess.
- **`hotato baseline check`.** Gates drift between a committed baseline result
  and a candidate result under per-dimension tolerances (`response_gap_sec:
  "+10%"`, `seconds_to_yield: "+0.05"`), per event and per dimension, exit 0/1/2
  with JUnit output. A one-sided or absent dimension is refused, never scored 0.
- **`hotato simulate --chat URL`.** Drives the scripted deterministic caller
  against a chat agent over local HTTP and records a timestamped transcript in
  the shape `hotato investigate --transcript` consumes, so a text agent goes
  from scenario to CI gate with no audio. Localhost by default; a non-local URL
  requires `--egress-opt-in`.
- **Acoustic health metrics (`hotato investigate`, audio path).** Per-channel
  SNR, percent-silence, energy-burst rate, and clipping fraction, reported as an
  `acoustic` block. Each states it is a signal measure, not intelligibility or
  intent; the transcript path omits it.
- **Robustness battery (`hotato battery robustness`).** Renders a recording at
  staged SNR, clipping, dropout, and jitter, scores each stage, and reports how
  the timing signals move across degradation. Byte-reproducible for a fixed seed.
- **Fleet latency percentiles.** p50/p90/p99 for `response_gap_sec`,
  `seconds_to_yield`, and `talk_over_sec` across a corpus, in the team trend and
  report. Nulls are excluded with a shown count, never treated as 0.
- **PR result reporting (`hotato contract verify --step-summary FILE`).**
  Appends a tight Markdown summary of the verify (verdict line, pass/fail
  counts, top failing contracts with measured timing) to FILE, made for
  GitHub's `$GITHUB_STEP_SUMMARY`. The root Action's contracts run uses it to
  put the verdict on the PR's job summary, ahead of the five-lane summary.
  Presentation only and fail-open: a render or write problem reports on
  stderr and never changes the verify exit code, and the Action's exit-code
  contract is untouched (an exact older hotato pin without the flag runs
  with its unchanged argv).
- **Score text and chat agents from a transcript (`hotato investigate --transcript FILE.json`).**
  Accepts a timestamped, speaker-labeled transcript of `{role|speaker, text,
  start, end}` turns and scores them through the existing turn-taking scorer with
  no recording, so agents without two-channel audio are scorable in the same
  complaint-to-CI-gate loop. The scoring engine is unchanged (the transcript is
  quantized onto the score hop grid and run through the diarize stub-backend
  seam). Because a sequential transcript cannot represent acoustic overlap,
  `talk_over_sec` and `premature_start_sec` are reported as null with a reason
  and the overlap-based candidate kinds are suppressed; `did_yield`,
  `seconds_to_yield`, `response_gap_sec`, and `caller_onset_sec` are reported,
  derived from the turn timestamps.

## [1.11.0] - 2026-07-20

### Added
- **Curated seeded persona pack (`hotato-voice-personas`).** Ships seven common
  voice-agent test cases inside the wheel (missed barge-in, backchannel that is
  not a floor-take, dead-air/silence, over-eager early response, caller
  talk-over, and fast/slow pacing), so a bare `pip install hotato` can list and
  run them by name with no file authoring: `hotato simulate --list` and
  `hotato simulate barge-in-missed --out ./sim`. Each entry is a real
  `hotato.scenario.v1` the existing deterministic caller renders; the pack adds
  a loader and manifest index, no engine, and scores nothing on its own.
- **`hotato investigate --demo`.** A no-recording first-run on-ramp: runs the
  scorer on a bundled two-channel demo call so a new user reaches the caught
  moment and the `investigate label` step with nothing of their own. It is the
  same scorer on a packaged sample (resolved as package data, so it works from
  any directory), mutually exclusive with a positional recording / `--stack` /
  `--call-id`.
- **`hotato contract verify --notify URL`.** Opt-in, repeatable webhook that
  POSTs a share-safe run-summary when the gate finishes: the pass/fail counts
  (`passed`/`failed`/`tampered`/`refused`/`assertions_failed`, kept as separate
  fields) and the top failing contracts' ids + measured timing, plus a Slack
  `text` line. No audio, credentials, transcript, or file paths leave the
  machine. Off by default; a non-http(s) scheme is refused before the re-score;
  delivery is fail-open, so a down webhook never changes the verify exit code.
  Reuses the existing `notify.py` path; see `docs/EGRESS.md`.

### Changed
- **`hotato start --demo --format json` leads with the activation on-ramp.** The
  JSON `next_commands` now lead with the `hotato investigate <event.wav>` step
  the human closing already prints (score the scorable call the demo just
  wrote) before the CI-scaffold commands, so `--format json` (agent) consumers
  get the same first step a person sees.

### Fixed
- **`hotato simulate <name> --out DIR` is byte-identical every run.** The
  single-run path stamped the manifest `created_at` from the wall clock, so the
  documented command was not byte-reproducible (only `transcript.json` /
  `trace.jsonl` were). It now defaults `created_at` to a reproducible instant
  (SOURCE_DATE_EPOCH-style), matching the `--matrix` path, so the full bundle
  (`conversation.json` included) matches across runs; `--created-at` or
  `$SOURCE_DATE_EPOCH` still pins a real timestamp.

## [1.10.1] - 2026-07-20

### Changed
- **The first catch reads as one shareable moment.** `hotato start --demo`
  closes with a next step that scores the demo's own `event.wav`, so the
  first command a new user runs already has a call to score. The catch leads
  with a plain-English sentence and two labeled signals, talk-over and
  response gap; `hotato investigate` leads with the caught moment; and the
  failure-record card renders the caller/agent overlap timeline.

## [1.10.0] - 2026-07-20

### Added
- **Reactive barge-in caller plan (`reactive_barge_in_plan`).** Builds a
  caller program that listens on an agent-speech-onset event, waits, says its
  line, then hangs up, timing the interrupt from the agent's speech onset
  rather than a fixed clock. Uses the existing `lifecycle` event kind, so the
  caller-plan schema and the CLI are unchanged. Hermetic-only; wiring to a
  live drive call against the deployed agent stays operator-gated.
- **Config-hash-bound release proof (`meets_release_proof`).** Adds
  `REQUIRED_FOR_RELEASE_PROOF` (the paired-proof dimensions plus
  `deployment_identity`) alongside `meets_paired_proof`: a release proof is
  stronger than a paired proof, passing only when the candidate deployment
  identity is config-hash-bound. Optional agent / deployment / config-hash
  identity threads through `fix_trial` into the pinned manifest; the defaults
  preserve byte-identical behavior.
- **`pr create` accepts contract bundles.** `--fixtures` now takes a
  `<id>.hotato` contract bundle from `hotato investigate label` /
  `hotato contract create` (or a directory of them) as well as a fixtures
  directory, detected by shape, never a flag. The PR body is built from each
  bundle's own `contract.json` (id, expected behavior, measured outcome,
  replay command) and the bundle is staged WHOLE under
  `tests/hotato/contracts/`, byte-identical (the bundle is
  content-addressed; nothing inside it is rewritten), with
  `hotato contract verify tests/hotato/contracts/` as the CI gate. The
  refusal on a directory that is neither shape names both accepted shapes.

### Changed
- **`investigate label` prints one next step that completes.** The follow-up
  guidance after a CI-ready contract is the exact `hotato pr create` command
  for the bundle it just wrote, and `docs/BAD-CALL-TO-CI.md`'s provider-call
  path now runs end-to-end as written (`investigate` -> `investigate label`
  -> `pr create`), with the `fixture promote` sequence kept as the
  alternate.

### Changed
- **`start --demo` ends with one clear next step.** The guided first run's
  closing collapsed from a fan of promote/run/card/say-do commands to a single
  next action, scoring your own call with `hotato investigate`, plus one
  condensed line for wiring it into CI. The full command set stays in the
  `--format json` `next_commands` payload, so agents get everything while a
  new developer sees exactly one step.

### Fixed
- **The read-only SQL guard cannot be hung.** `SqlStateAdapter`'s
  read-only check matched leading whitespace with a catastrophic-backtracking
  regex (over 5s on ~1KB of leading whitespace); it is now a linear scan that
  accepts exactly the same queries (verified across 27 equivalence cases) and
  stays O(n) into the millions of characters. Also swapped two insecure
  `tempfile.mktemp` calls in the test suite for `mkstemp`.
- **Auto-opened reports now open on Ubuntu.** `hotato doctor` and `hotato
  demo` wrote their HTML report into the system temp dir and opened
  `file:///tmp/...`; the default browser on Ubuntu is a snap that cannot read
  `/tmp`, so the report opened to "file not found" (and `webbrowser.open`
  reported success, so no fallback printed the path). The reports now default
  into the working directory, and the open helper stages any
  browser-unreachable path under a non-hidden `$HOME` directory before
  opening.
- **`docs/RECAPTURE.md` signing note corrected.** The doc said bundle
  signing was unimplemented; `attest.py` (HMAC-SHA256) and `sign.py`
  (Ed25519) provide bundle authenticity signing today, so the note now
  describes the available signature (an unsigned bundle stays
  unauthenticated).

## [1.9.0] - 2026-07-17

### Added
- **Telephony lifecycle plane: `hotato telephony`.** `capabilities`,
  `create`, `status`, `cancel`, and `export` drive one provider-agnostic
  call-lifecycle controller with per-provider declared capabilities,
  bounded provider pulls shared with `capture`/`drive`, and a redacted
  lifecycle receipt (`telephony-receipt.v1`) whose export states lifecycle
  facts only, never a media-delivery claim. Each subcommand carries the
  documented exit-code contract in `hotato describe`. Docs:
  `docs/TRANSPORT-RUNTIME.md`.
- **Caller plane: `hotato caller run/verify`.** Runs a scripted, hybrid, or
  generative caller program against a target transport and packages every
  artifact into a content-addressed caller package (`caller-plan.v1`,
  `caller-result.v1`, `caller-session.v1`); `verify` independently
  reproduces the package and hash-compares every bound artifact. Speech
  comes from a pinned local Piper TTS engine (`docs/PIPER-CALLER-TTS.md`);
  LiveKit session support stays an optional, lazily loaded integration
  (`docs/LIVEKIT-CALLER-SESSION.md`, `docs/GENERATIVE-CALLER.md`,
  `docs/CALLER-SIDECAR-PROTOCOL.md`).
- **Load plane: `hotato load telephony|caller run/verify`.**
  Closed-concurrency staircase and open-arrival workloads with a per-child
  evidence package (`load-plan.v2`, `load-result.v2`, `load-evidence.v1`),
  queue delay, dropped starts, blocked/error rate, completion, and
  endpoint-match rate reported separately (never blended), and an
  adversarial offline verifier that refuses tampered, replayed, partial, or
  wrong-child packages. Docs: `docs/CALLER-LOAD.md`,
  `docs/LOAD-AND-RECOVERY.md`.
- **Production evidence plane: `hotato production`.** A loopback evidence
  gateway (`serve`, `ingest`, `status`, `finalize`, `maintain`, `alerts`,
  `audit`, `delete`) over a local SQLite store with a verifiable audit
  chain, plus `export-regression`/`verify-regression` for
  offline-verifiable regression candidates promoted through the atomic
  no-replace publish. `hotato serve --production-db` projects manifests and
  alerts from that store read-only into `/health`, without payload access
  and without importing production rows into the fleet registry. Docs:
  `docs/PRODUCTION-MONITORING.md`; deployment reference (Compose topology,
  loopback binds, firewall manifest): `deploy/control-plane/`.
- All four planes above are offline-verified: the shipped suite exercises
  them hermetically against recorded provider shapes and local processes.
  Live carrier, provider, sustained-load, and production-durability
  behavior is qualified only by the external acceptance gates
  (`deploy/control-plane/README.md`).
- **`hotato start --demo` act two: the say-do check.** After the timing act
  (unchanged, still first), the guided first run now evaluates ONE say-do
  conversation check end to end, offline, over a bundled scripted
  conversation (`data/demo/saydo/`, mirroring the reference agent's
  `refund-claimed-not-issued` job): the agent says the refund was sent; the
  trace carries no `issue_refund` tool span and the post-call state's
  `refund_status` stays `"none"`, so the check FAILS by design through the
  same `evaluate_conversation_test` path `hotato test run` drives. Every
  packaged file is verified against the sha256 its manifest records, the
  bundle plus the evaluated `hotato.test-run.v1` result land under
  `saydo/` in `--dir`, the printed replay command
  (`hotato test run saydo/test.json ...`) exits 1 like the CI gate it is,
  and the narrated catch is checked against the evaluated results before it
  is printed (claim assertion PASS, tool + state assertions FAIL) -- a
  mismatch fails the run loudly instead of shipping an unbacked story.
  `--format json` gains a `saydo` block. `start --demo` still exits 0.
  Docs: `docs/START.md`.
- **`hotato card`: the say-do failure card (sixth kind).** A `hotato test
  run` result (kind `hotato.test-run`) whose deterministic lane failed a
  tool/state evidence assertion (`tool_result`, `tool_call`, `tool_error`,
  `http_result`, `state`, `state_change`) now auto-detects into a
  claim-vs-evidence card: the failing assertion's id and kind, its span
  refs when the evaluator recorded any, and its share-safe `public_reason`
  (allowlisted structured fields only -- never transcript text, a tool
  payload, or a state value). The failing outcome-tagged evidence assertion
  leads deterministically; a result with no failing tool/state evidence
  assertion is refused (exit 2). Same SVG invariants as the other five
  kinds: byte-deterministic, no timestamp, no accuracy number, inline color
  only, redacted by default. A committed example
  (`docs/assets/cards/say-do-card.svg`) joins the generator and its
  lockstep test. Docs: `docs/CARDS.md`.
- **`http_result`: a deterministic HTTP-exchange assertion kind.** Reads
  `http_exchange` spans already present in the ingested
  `hotato.voice_trace.v1` trace (`method`, `url`, `status_code`, `response`)
  and checks the declared method, URL regex, status set, and response subset.
  Evaluation never performs a request; the kind shares the Authority-1 wall
  with `tool_result`/`tool_error` (no transcript read, no model path),
  reports INCONCLUSIVE when no trace was supplied, and projects into Failure
  Records as `http_exchange` outcome evidence with redacted request/response
  classes. The counterexample compiler refuses an `http_result` target (the
  scripted simulator emits no exchange evidence). Docs: `docs/ASSERTIONS.md`.
- **`hotato.errors.rename_no_replace`: atomic no-replace publish.** Publishes
  a temp file or directory at its destination in one atomic step and refuses
  an existing destination with `FileExistsError`. Capability-gated, never
  platform-named: a libc no-replace rename syscall where the runtime exposes
  one, else an `os.link` + `os.unlink` file publish or a mkdir-claim
  directory publish (Windows included). `hotato regression prepare` promotes
  its bundle through it, so a destination that appears between the up-front
  existence check and the rename is refused, never clobbered.
- **`hotato run --snr-gate-db`: opt-in low-SNR scorability gate.** Below a
  measurable per-channel SNR the energy VAD's dynamic-margin cap (threshold =
  peak minus `dyn_margin_db`) saturates, agent activity never ends, and a
  correct yield scores as a false 3.0 s talk-over. Measured on the reference
  fixture: uniform noise flips the verdict between 19 and 18 dB per-channel
  SNR, babble between 21 and 20 dB; the hardest shipped pass tier (gold noise
  family) bottoms out at a 23.8 dB noise floor. The gate estimates each
  channel's stationary SNR deterministically and refuses to score
  (not-scorable, reason `low-snr`, the standard exit-2 contract) when either
  estimate falls below the floor; bare `--snr-gate-db` uses 22.0, which
  equals `dyn_margin_db`, the geometric constant of the cliff. Off by
  default, and the default output is byte-identical with the gate off.
  Curve and mechanism: `docs/BENCHMARK.md` ("Noise floor and the verdict
  cliff").
- **`hotato bench run` / `hotato bench verify`.** A versioned freeze of the
  shipped scenario batteries (the packaged battery plus the four
  `corpus/suites/` tiers), pinned by content hash. `bench run` scores one
  battery end to end and writes a content-addressed result (per-suite pass
  counts, per-signal ms-error distributions, confusion cells; no blended
  score anywhere, code-enforced). `bench verify` re-executes the pinned
  battery and hash-compares the canonical result bodies: exit 0 on a match,
  1 when re-execution does not reproduce the stored result, 2 (refused) on
  a malformed or tampered result, an unknown battery, or a local battery
  whose content hash differs from the pinned one. Protocol:
  `docs/BENCH-SPEC.md`.
- **`spec/`: the contract wire format as an open spec.** The shipped
  `contract.json` JSON Schema (`spec/contract.schema.json`, a byte-identical
  copy of `src/hotato/schema/contract.v1.json`, kept in lockstep by test),
  the stability promise (`spec/README.md`), and the exact canonical-bytes +
  content-addressing rules as implemented, with file and function citations
  (`spec/CANONICALIZATION.md`).

### Fixed
- **Windows portability of the artifact store.** The store's openat-style
  containment primitive (trusted directory descriptors + `dir_fd`-relative
  operations) has no Windows equivalent; platforms without `dir_fd` support
  now take path-based branches whose containment rests on a realpath prefix
  check, failing closed on escapes. Raw `os.open` byte I/O gains `O_BINARY`
  (zero on POSIX) so the Windows CRT's text translation cannot rewrite bytes
  under content addressing. POSIX behavior is unchanged.

## [1.8.1] - 2026-07-16

### Fixed
- **State-verdict evidence binding.** A `state` outcome verdict now binds to
  the specific evidence IDs it was judged on, and `verify` REFUSES (exit 2)
  when a bound evidence ID is missing from the record or does not cover the
  asserted state -- a verdict can no longer ride on evidence that was never
  about it.
- **File-based runs record `origin: fixture`.** Runs scored from local files
  are recorded as `fixture`, never `real`; the serve views accept and label
  the `fixture` origin and keep the three origins (`real` / `simulated` /
  `fixture`) unmerged everywhere, so provenance survives from ingest to
  dashboard.
- **Release taglock toolchain detection.** The build-exercising release tests
  now require a real importable `build` module (`spec.origin is not None`)
  instead of being fooled by a stray `build/` namespace directory -- fixes the
  `sdist-guard` CI job, which failed on `python -m build` inside the extracted
  sdist tree.

### Changed
- **README lead: "Regression testing for voice agents."** The category line
  now leads every surface (README, PyPI, GitHub About); the wedge line sits
  second. How-it-works flowchart is top-down so GitHub's mermaid controls
  no longer overlap the verdict boxes; banner sized to 442 px.

## [1.8.0] - 2026-07-15

### Added
- **The Failure Record share loop.** A failed, inconclusive, or errored test
  now yields one share-safe `hotato.failure-record.v1` artifact answering what
  failed, the evidence, the owning CI lane, and how to verify it -- rendered as
  JSON, Markdown, HTML, and SVG.
  - Evidence-specific, share-safe headlines: a controlled `public_reason`
    projects the lane and one bounded observed fact (e.g. `Conversation
    failed: Agent did not yield; measured talk-over was 0.25 s.`) from
    allowlisted structured fields only -- the raw evaluator reason never enters
    a share-safe record. Every generated record validates against the oracle
    and the shipped JSON Schema.
  - `hotato record verify RECORD [--evidence-root DIR]`: the public-reader
    command. Checks schema, content address, authority wall, reproduction
    contract, reliability semantics, and share-safe privacy; opens no socket
    and mutates no file.
  - `hotato record render SOURCE --all [--limit N]`: renders one record per
    non-passing unit into digest-named directories under a closed,
    deterministic `hotato.failure-record-index.v1`.
  - `hotato start --demo` emits the canonical Failure Record automatically and
    scaffolds the durable starter next-step.
  - The GitHub Action renders one share-safe Failure Record per non-passing
    unit by default (`render-records`, `record-limit`), with digest-scoped
    contained output and record counts in its summary. It performs no upload,
    comment, notification, telemetry, network call, or permission escalation,
    and a renderer error can never change the evaluation's exit code.
  - A restrained one-line footer (`MIT · hotato.dev · Try it: uvx hotato
    start --demo`) plus a version-pinned verify command appears in Markdown,
    HTML, and SVG; the JSON stays a pure evidence object.
- **Public Voice Failure Atlas reproduction.** Each published Atlas record
  carries structured `reproduction_metadata` (exact hotato version, committed
  bundle path and digest, selector, working directory, expected record id).
  The displayed command chain is generated from that metadata, and a
  clean-directory run of it -- `contract create` -> `contract verify` ->
  `record render`, with no stored result injected and no package version
  patched -- reproduces the record's own published `record_id`. Version, asset,
  command, or terminal-id drift fails publication; superseded content addresses
  are retained as history.

### Changed
- **Release-integrity and fleet hardening (27 fixes).** Source archives build
  only from the immutable tagged tree and clear stale `dist/` first; a test
  rejects any non-git-tracked sdist member. Human-authority labels are gated
  behind an explicit reviewer and attestation, and recompute is pinned to the
  manifest's scorer config against the label's own audio. Verdicts gate on
  cross-channel leakage, `--confirm-channels` clears only a channel swap (never
  crosstalk), and MCP tools return the uniform control envelope on bad input.
  The fleet store content-addresses via a single-stream publish with
  no-follow containment, receipt-gated clone deletion, and atomic mint; Action
  outputs write with no-follow exclusive semantics; the Retell webhook template
  verifies the documented `v=,d=` signature.

## [1.7.0] - 2026-07-14

### Added
- **`hotato.sdk`: the typed Python SDK.** Frozen dataclasses over the same
  code paths the CLI uses, fields verbatim from the CLI JSON: `run_suite`,
  `run_single`, `verify_contracts`, `investigate`, `compile_counterexample`,
  `verify_counterexample`, `transcribe`. The package ships `py.typed`, so a
  type checker reads it as typed. See `docs/SDK.md`.
- **TypeScript SDK at `sdk/typescript`.** A zero-dependency typed client that
  drives the CLI's JSON contract from Node: `runSuite`, `verifyContracts`,
  `compileCounterexample`, `predicate` with bisect exit semantics, and typed
  refusal errors. Tested against the CLI on the bundled fixtures.

- **Release integrity.** Source archives build only from the tagged tree via
  `scripts/build_release.py` (a `git archive` export at a fixed umask), and a
  test rejects any sdist member that is not git-tracked. Fleet contracts seal
  the real reviewer, rationale, stack, and candidate into the signed record,
  derive collision-free ids, and label atomically. `demo`/`doctor --format
  json` write exactly one JSON document to stdout. OS classifiers name Linux
  and macOS, the platforms the suite runs on.

## [1.6.2] - 2026-07-14

### Added
- **`hotato init ci`: the turn-taking gate for GitLab CI, Jenkins, Azure
  Pipelines, and CircleCI.** `hotato init ci --system
  {gitlab,jenkins,azure,circleci}` writes the one canonical config each
  system reads (`.gitlab-ci.yml`, `Jenkinsfile`, `azure-pipelines.yml`,
  `.circleci/config.yml`): install the pinned hotato release, verify
  `contracts/`, re-score `fixtures/`, publish the JSON reports plus the
  JUnit file, and fail the pipeline on a regression. Gates are guarded, so
  an empty `contracts/` or `fixtures/` directory stays a green starting
  state. See `docs/CI.md`.

### Changed
- README and all docs rewritten for clarity: point-first headings, one idea
  per sentence, front-door pages readable in under a minute. Every command,
  link, and scope boundary is preserved.
- Emitted paths and the scorer-identity hash use forward slashes on every
  OS, so artifacts and `wheel_hash` are byte-identical across machines.
  POSIX-only tests carry explicit skip reasons on Windows.


## [1.6.1] - 2026-07-14

### Changed
- First run leads with `uvx hotato start --demo` everywhere, so the first
  command works on a machine with an externally managed Python. pip stays
  shown for CI and container images, and pipx or a virtualenv for a project
  install.
- The demo and `contract verify` output reads as a designed surface: a metric
  with no finite value shows `n/a`, times carry their `s` unit, and a bundle
  whose canonical digest matches reads as `integrity: intact`. The stored
  `authenticity` field and schema are unchanged.


## [1.6.0] - 2026-07-14

### Added
- **Transcription cache with verify-by-diff.** Transcripts are cached
  content-addressed (audio bytes + model + device + compute type + language +
  options); a hit replays the byte-identical stored transcript.
  `--no-transcribe-cache` re-runs the model fresh and surfaces any drift as a
  diff beside the cached baseline.
- **Silero VAD runs directly on onnxruntime.** The MIT-licensed
  Silero model ships inside the package and the `[neural]` extra
  installs onnxruntime + numpy. Segmentation output is equivalence-tested
  against the reference implementation.

### Added
- **Proof-preserving counterexample compiler.** `hotato counterexample compile`
  reduces one failing deterministic scripted scenario to a private runnable
  capsule while preserving a source-selected structured failure branch. The closed
  `hotato.reducers.v1` deletion algebra can earn a replay-verified 1-minimal
  claim or report budget exhaustion without upgrading the claim. Strict
  verification binds the source-to-final transform chain, evaluator source
  digest, result/content/trace identities, derived reports and scripts, and a
  resource-bounded manifest. Current-evaluator reproduction, `git bisect`
  predicate semantics, share-safe export, machine JSON, and MCP parity ship on
  the same local, deterministic path. The scripted proof lane covers 15
  assertion kinds through 48 closed, schema-coupled failure branches.

### Security
- **Counterexample capsules refuse bounded integrity violations and excessive
  proof work under the v1 snapshot model.** Private inspection binds the
  embedded source, oracle, target identity, every proof artifact, and canonical
  human projection. Share-safe capsules use an exact member allowlist and
  canonical reports. Manifest members, streaming
  journals, JSON depth/number handling, scripted evidence, and proof-regex work
  have explicit limits before replay. Minimality verification refuses more than
  512 accepted transformations and 512 remaining deletion units. Accepted
  steps require fresh evaluations, and proof-lane regexes exclude variable
  quantifiers so an untrusted no-match search cannot introduce backtracking
  amplification.

### Fixed
- Failure identity distinguishes missing evidence from mismatched values across
  tool arguments/results, state, entities, and termination attributes; ordering
  distinguishes an absent step from one present before the accepted prefix;
  latency distinguishes a declared measurement from the simulator default.
  Minimization cannot delete the decisive evidence and retain a coarser branch.
- Coarse reduction descends into free-form mock tool arguments and results, so
  unrelated payload entries can be deleted while the keyed mismatch survives.
- Share-safe reports expose a closed payload-free failure code while omitting
  source fields, keys, rule names, reducer paths, and runnable inputs.

## [1.5.4] - 2026-07-14

Documentation and packaging refresh.

### Documentation
- README and docs streamlined for scannability, and optimized to render cleanly
  on narrow / mobile screens: wide tables restructured into readable lists,
  long code lines wrapped, dense diagrams normalized. The README (which is also
  the PyPI project page) states verified-Linux CI support plainly.

### Build & CI
- A Ruff lint gate (import-sort, pyflakes, bugbear) runs in CI as a green
  ratchet, plus an MCP tool-registration smoke job.
- Release builds run through a pinned, hash-checked composite build action for
  reproducible sdists and wheels.


## [1.5.3] - 2026-07-13

Data-loss and security hardening from a continued independent audit.

### Security
- **Deleting a recording never destroys another workspace's evidence.**
  `delete_recording` previously unlinked the shared content-addressed blob with
  no reference check, so deleting one workspace's recording could remove a blob
  another workspace still referenced (same digest via dedup). It now revokes
  only the caller's pointer and removes the shared bytes ONLY when no workspace
  still references the digest; the content store validates canonical digests and
  refuses paths that escape the store (symlink fan-out), and legal hold blocks
  pointer revocation. Registry roots remain the authority; CAS lineage is never
  an ACL.
- **Outbound requests stop leaking credentials.** A redirect to a different
  origin (scheme, host, or port, including an https->http downgrade) now strips
  `Authorization`, `Cookie`, and `Proxy-Authorization` and re-runs SSRF/private-
  target validation; and URLs are sanitized (basic-auth, query tokens, signature
  params, fragments removed) before appearing in any error message, log, or CLI
  text.
- **Recording/media downloads are bounded.** A shared bounded reader refuses a
  declared-oversize body before reading and streams in fixed chunks, so peak
  memory no longer scales with response size across the download call sites.

### Fixed
- Canonical JSON rejects non-finite floats (NaN/Inf) instead of emitting them.
- Every MCP tool result and error carries the uniform control envelope
  (evidence_status / refusal_reason / artifact_digests / pending_irreversible_action).
- Redaction validation rejects empty/reversed/negative/overlapping spans, a
  same-file alias, a no-op, and truncated PCM with a clean error (no crash), and
  reports the requested spans.
- Query-token stripping percent-decodes keys, so an encoded token key no longer
  leaks its value.
- `test run --out <dir>` no longer fails when the home directory is uncreatable.

### Changed
- The README banner is compact enough to render without clipping on a mobile
  viewport.


## [1.5.2] - 2026-07-13

Security and correctness hardening from an independent validation pass.

### Security
- **Evidence reads are authorized by live workspace registry roots, not content
  presence.** `hotato serve`'s `/evidence/<digest>` previously served any blob
  present in the shared content-addressed store, so a digest acted as a
  cross-workspace capability: an authenticated request could read another
  workspace's evidence by digest, and a blob orphaned by deleting its
  workspace's only live root stayed readable. Every evidence read now requires
  the digest to be reachable from a live registry root scoped to the caller's
  workspace (a direct reference edge, or one hop through a rooted manifest's own
  declared artifacts -- registry authority, never CAS lineage), and returns an
  identical 404 for unreachable and absent digests so no existence oracle
  remains.
- **Share-safe Failure Records reject embedded Windows-absolute paths.** The
  scrubber and validator now recognize drive-letter (`C:\...`), UNC
  (`\\server\...`), and embedded/mixed-separator absolute paths anywhere in a
  string, closing a local-filesystem-identity disclosure under the
  `share-safe-v1` profile.

### Fixed
- **Capability routing** rejects an arbitrary caller `contract_uri` (only the
  documented Hotato spec URI or none), pairs a missed addressed bid with a false
  trigger only when both share the same battery and configuration, and degrades
  an under-labelled addressed event to `engagement_control` instead of silently
  returning no requirement.
- **Reference-run artifacts are byte-reproducible.** The conversation manifest
  timestamp resolves deterministically (an explicit value, then
  `SOURCE_DATE_EPOCH`, then a fixed epoch) instead of the wall clock, so two
  seeded runs produce byte-identical conversation artifacts.
- **Voice Failure Atlas**: the publication gate rejects drive/UNC/backslash
  paths OS-independently, stored render transcripts match the CLI exactly, and
  attribution is footer-only.
- **Fleet**: a trial is approvable only with an approval-eligible verdict above
  the evidence floor (a refused, evidence-tier-zero experiment can no longer be
  approved), and `discover` binds the resolved recording id so a contract can be
  created from the ingested call.
- **MCP**: the server reports hotato's application version (not the transport
  SDK's), and the tool inventory is a single canonical source shared by the
  server, docs, and tests.
- **CLI machine output**: `capture --format json` and `start` route progress
  lines to stderr so stdout is a single parseable JSON object, and
  `start --demo --dir` creates a missing nested output directory (still refusing
  a path that exists as a non-directory).
- **Neural provenance**: a `--backend neural` run labels the non-reference
  backend in the event JSON (additive `vad_backend`); the default energy path
  emits no such key and stays byte-identical.
- **Cold-path evidence** redacts absolute paths recursively and separates
  deterministic artifacts from timestamp-bearing ones, so the committed proof
  reproduces from the released wheel and leaks no local paths.
- **Packaging/metadata**: the SBOM declares its coverage scope explicitly,
  `docs/CI.md` pins one canonical current-release example, and
  `requires-python` carries a documented support policy.

### Changed
- The reference reference-agent kit and shipped shell scripts are pinned to LF
  line endings, so a normal Windows checkout no longer rewrites digest-pinned
  evidence to CRLF and invalidates its byte oracle.
- `hotato init` machine-JSON locators are normalized to `/` on every platform.


## [1.5.1] - 2026-07-13

### Changed
- **PyPI links resolve.** The PyPI long description is now `README.pypi.md`,
  generated by `scripts/build_pypi_readme.py` from `README.md` with every
  repo-relative link rewritten to an absolute GitHub URL, so links on the PyPI
  page resolve instead of 404ing against pypi.org. A staleness test keeps it
  current and asserts no repo-relative link remains.
- **The default Action gate makes zero package-index requests.** In `action`
  mode the pinned checkout now runs directly off `PYTHONPATH` (gate.py invokes
  `python -m hotato`), so there is no pip step, no isolated build backend
  fetched, and no index contact -- the executed code is exactly the pinned
  revision. The exact-version pin mode still installs from PyPI, its documented
  intent. `docs/CI.md` shows the canonical full-commit-SHA pin.


## [1.5.0] - 2026-07-13

The Voice Failure Atlas and the delta prove-and-stop gate (deltas D5, D6).

### Added
- **Voice Failure Atlas builder** (delta D5): a
  deterministic, static, server-rendered site generator
  (`scripts/build_atlas.py`, stdlib-only) built from typed sources under
  `atlas/{records,contracts,implementations}/`, schema-validated against three
  new schemas (`hotato.atlas-record.v1`, `hotato.atlas-contract.v1`,
  `hotato.atlas-implementation.v1`). Every seeded record embeds a real
  `hotato.failure-record.v1` projection and a verbatim CLI transcript, both
  produced by actually running `hotato contract create` / `verify` / `record
  render` against the bundled share-safe `examples/funnel-demo/` fixtures --
  never invented. The builder computes every capability verdict by calling
  the real D3 router (`hotato.capability_routing.route_capability`); a typed
  source never carries a pre-baked routing outcome. A hard publication gate
  (schema+digest validity, evidence traced, release/consent/license present,
  share-safe profile, safe relative paths) decides what is indexed, and the
  bundled funnel-demo battery's own paired evidence demonstrates the
  backchannel-exclusion rule end to end: the "yielded to an addressed
  backchannel" record routes to `turn_intent_discriminator`, and the
  addressee-gate-eligible pattern class ships as an honest, unindexed,
  zero-record stub since no cleared non-addressed-speech fixture exists yet.
  Two builds from the same sources are byte-identical. `tests/test_atlas.py`
  (27 tests, including a gate check that an `origin=fixture` record's
  cited fixtures resolve to shipped files under `examples/`).

- **Cold-path proof** (delta D6): `scripts/cold_path_proof.py` records
  share-safe evidence that a clean install of the released package runs the
  credentialless offline first-run (`hotato start --demo`) with no key and
  zero intervention. Every recorded string is path-redacted and the
  deterministic evidence is byte-identical run to run, so a clean rerun
  reproduces it. The two human cold batteries (unfamiliar engineers; hosted
  starts) are recorded as un-fabricated and never filled with invented counts.
  `tests/test_cold_path_proof.py` asserts the path-hygiene and reproducibility
  invariants.

## [1.4.1] - 2026-07-13

Supplied interaction labels and the capability router that reads them (deltas
D2, D3), plus the consumer Action hardened to install and gate on itself.

### Added
- **Interaction labels v1** (`hotato.interaction-label.v1`, delta D2): optional,
  backwards-compatible metadata about one event -- `speech_presence`,
  `addressed_to_agent`, `floor_intent`, `label_authority`, `label_ref`. Every
  field is supplied by a human, a trusted source, or a marked fixture; Hotato
  never derives addressee or turn intent from timing, energy, transcript, or a
  model verdict. An event with no label reads as all-unknown, so existing
  artifacts stay valid. Stdlib-only validator, cross-checked against the JSON
  Schema; the never-infer guarantee is asserted in tests.
- **Capability routing v1** (`hotato.capability-requirement.v1`, delta D3): a
  pure, deterministic router that reads SUPPLIED interaction labels on a paired
  addressee-control battery and routes to the narrowest capability the paired
  evidence supports (a missed addressed floor bid plus a false trigger on the
  opposite risk), or to no recommendation at all. It never infers addressee or
  intent, never reads audio, names no vendor, and emits a provider-neutral
  verdict: capability id, evidence refs, acceptance tests, the input-health
  causes it checked and cleared, and an optional neutral contract URI.
  Insufficient or untrusted labels route to `engagement_control` with the
  missing axes listed. Seven routing fixtures + validator-checked schema.
- A root composite GitHub Action (`action.yml`): a repository with no hotato
  source runs a committed suite, conversation test, or contract verification,
  gets a five-lane job summary on pass and on failure, reads artifact paths
  from step outputs, and gates on hotato's own exit code. The default run
  installs the pinned Action revision itself with `--no-deps` (no package
  index, no model, no ASR, no Node tool, no external judge) and needs only
  `permissions: contents: read`; artifact upload stays an explicit consumer
  step. A conformance fixture (`tests/fixtures/action-consumer/`) plus a
  local harness (`tests/test_action_consumer.py`) cover pass, mixed-fail,
  inconclusive, absent-lane, advisory-unavailable, malformed, and
  path-with-spaces cases against recorded machine results, and the
  `action-smoke` CI job runs the consumer shape against the local checkout.
  Consumer usage: docs/CI.md, "The root Action".

## [1.4.0] - 2026-07-13

The Failure Record and the conformance-for-PRs foundation.

### Added
- **Failure Record v1** (`hotato.failure-record.v1`): a content-addressed,
  five-lane record projected from a test-run, suite-run, or contract-verify
  result. `hotato record render SOURCE[#TEST_ID] --out DIR` renders it to
  deterministic JSON, Markdown, inert self-contained HTML, and a 1200x630 SVG,
  all carrying the same record id. Outcome claims cite tool/state evidence;
  transcript-only outcomes are refused. Safe projection excludes raw audio,
  transcript bodies, payload values, secrets, environment values, and absolute
  paths by default.
- **Consumer GitHub Action** (root `action.yml`): an unrelated repository can
  pin it by commit SHA to run a committed Hotato suite/test/contract and get a
  five-lane job summary (with the reproduction command and acceptance-check
  ids) on pass and failure, artifact and exit outputs, and hotato's own gate
  status as the step exit. Read-only permissions; the default gate installs no
  model, ASR, Node tool, or external judge.
- **`hotato regression prepare`**: turn one confirmed failure into a sanitized,
  deterministic, committed regression bundle on disk (rights and redaction read
  from versioned metadata files). It prepares files locally and stops; it never
  uploads, commits, opens a pull request, or changes an agent.
- **Failure record viewer in `hotato serve`**: a read-only `/records` list and
  detail view over the workspace records, token-gated and path-contained, with
  an explicit empty state.

## [1.3.3] - 2026-07-13

First-run truth, paste-safe guidance, and a workspace that opens itself.

### Fixed
- The demo contract is built from the declared missed interruption, selected by
  evidence fields (never candidate rank). The prior positional selection could
  present an unscorable stop-without-caller event as the demo failure, with a
  talk-over of 0.0s contradicting the printed story; the selected event now
  verifies scorable with a measured talk-over. Zero or ambiguous matches raise
  loud internal-contract errors instead of shipping the wrong moment.
- Every example command hotato prints is runnable as-is on one line, across the
  demo next steps, setup/init scaffolds, scan/fixture/loop/investigate hints,
  and all help epilogs: angle-bracket placeholders became concrete values or
  bracket-free names, backslash line-continuations were joined, and inline
  shell comments moved to prose. A guard test now walks the guided surfaces
  and the full help tree to keep them paste-safe.

### Changed
- hotato serve opens the browser to the working token-carrying URL on start
  (--no-open or a non-interactive terminal skips it), prints that URL
  prominently, and greets a token-less visit with a short landing page that
  explains how to get in. The five views were polished; access stays
  token-gated and read-only.
- README, docs, and the CLI first-run screen state capabilities from strength:
  boundary claims were rewritten as what each mechanism does, with genuine
  scope limits kept and stated plainly.

## [1.3.2] - 2026-07-13

First-run experience, docs, and metadata.

### Added
- A first-run screen for `hotato` (run with no subcommand): an ASCII logo, the
  one command to try (`hotato start --demo`), and the browser workspace
  (`hotato serve`). Color is optional and gated on an interactive terminal
  (respects NO_COLOR), it degrades to plain text when piped or on a narrow
  terminal, and every command shown is copy-paste-safe. Still zero runtime
  dependencies.

### Changed
- README leads with an ASCII logo hero; the banner image moves alongside the
  five-dimension section. Rebuilt for clarity and organic reach: pain-led hook, the per-dimension
  scorecard surfaced high, a dedicated CI-gate section, and a corpus-contribution
  path; skimmable structure.
- Revamped repository banner and added a social-share card, matched to the
  hotato.dev brand and the conversation-QA positioning.
- PyPI metadata: a pain-led Summary, expanded keywords, full trove classifiers,
  and richer project URLs (Documentation, Changelog, Bug Tracker).
- CONTRIBUTING and the issue/PR templates reframed to conversation QA with a
  five-minute first-contribution on-ramp and the corpus loop front and center.

## [1.3.1] - 2026-07-13

A pre-launch hardening pass driven by an adversarial audit of the 1.3.0 wheel:
every user-killer, security hole, and broken-quickstart found in a fresh install
is closed here. No schema or API change; every fix is behavior- or copy-level.

### Fixed
- **CI gate no longer greens on a judge that could not run.** `hotato rubric run
  --gate` and `hotato test run --gate-judge` now exit non-zero when the judge
  backend ERRORs (down/unreachable Ollama, an exception), not only on a FAIL --
  a judge that did not run is not a pass, and a gated exit 0 must mean the check
  ran. INCONCLUSIVE (the model ran but abstained) stays advisory;
  suites gate it via `inconclusive_policy`. Advisory (no `--gate`) is unchanged.
- **`hotato start` no longer prints raw `None`.** A missing decision-margin,
  time-to-yield, or talk-over value renders as `n/a` (matching the rest of the
  CLI) instead of `Nones` / `None` on the "top candidate" line.
- **Credential-safe redirects on the config-inspect path.** `hotato inspect`
  (`inspect_vapi` / `inspect_retell`) now installs the hardened opener before
  sending its `Authorization: Bearer <vendor key>` request, so a cross-host
  redirect can no longer exfiltrate the API key -- closing the one credentialed
  HTTP path that had missed the SSRF-safe opener the judge and state adapters
  already use.
- **Copy-paste-safe machine hints.** Every `--format json` "next" command
  (`fixture create`/`promote`, `contract create`, `init webhook`/`starter`,
  `loop`, `investigate label`) shell-quotes interpolated paths, so a workspace
  path with a space no longer breaks the exact command hotato tells an agent to
  run.
- **`hotato start` drops two unfinished flags.** `--stack` / `--folder` were
  stubs that printed "not yet in this build"; they are removed from the flagship
  command. Use `hotato sweep` / `hotato analyze` to score a live stack or folder.
- Self-host docs: the local-model-judge and compose commands in SELF-HOST.md are
  corrected to the real CLI contract and run as written; the seeded demo now
  carries data across all five scorecard dimensions.
- `hotato simulate` has a working first-run path from a bare install (a packaged
  example / `--init`), a docs/SIMULATE.md quickstart, and clearer scenario errors.

### Changed
- README and llms.txt lead with the always-works `pip install hotato && hotato
  start --demo` (the `uvx` form is offered as a zero-install alternative), and
  now surface the full 1.3.0 conversation-QA surface -- the five-dimension
  scorecard and the test/suite/rubric/simulate/serve commands -- so the front
  doors describe the product the release is named for.
- Reduced authenticity-protest and "honesty wall" branding across user-facing
  copy in favor of plainly stating what each mechanism does.

## [1.3.0] - 2026-07-13

The Conversation QA Foundation. Hotato evolves from a turn-taking analyzer into an
open-source, self-hosted conversation-QA system for voice agents: simulate, evaluate,
review, and track calls across five dimensions -- outcome, policy, conversation, speech,
reliability -- with the evidence behind every result. Deterministic checks stay
structurally separate from a model-judged rubric lane; there is no blended score.

### Added
- **Conversation Test + Conversation Artifact.** `hotato.conversation-test.v1` is the
  primary unit -- one file defining a caller goal + facts + behavior, environment,
  expected tools, deterministic and rubric assertions, and repetitions. `hotato.conversation.v1`
  is the canonical evidence artifact binding audio, transcript, trace, evaluations, review,
  and provenance by digest; `hotato conversation verify` re-hashes every child and refuses on
  tamper. `hotato test run <conversation-test>` evaluates one call end to end into an artifact
  plus a per-dimension scorecard.
- **The five-dimension scorecard.** Results group by dimension (outcome / policy / conversation
  / speech / reliability), each with its own pass/fail/inconclusive counts -- never a merged or
  blended number, structurally forbidden in every schema.
- **State-grounded outcomes (Authority 1 & 2).** Twelve new deterministic assertion kinds
  (tool_result, tool_error, state, state_change, handoff, dtmf, termination, latency,
  timing_contract, entity_accuracy, sequence, count) read the authenticated trace or a post-call
  state adapter -- never the agent's spoken claim. An LLM verdict is structurally unable to
  satisfy a state/tool_result assertion.
- **Real state adapters.** `HttpStateAdapter` + `SqlStateAdapter` query a system of record
  (injection-safe parameterized SELECT-only; unreachable state -> INCONCLUSIVE, never a guess);
  network paths are egress-opt-in. `docs/STATE-ADAPTERS.md`.
- **Rubric / local-model judge (`hotato rubric`).** Model-judged assertions run against a real
  local model (Ollama by default -- zero egress) or an opt-in hosted endpoint, with pinned model
  digest, content-addressed verdict cache (byte-identical replay, `--no-cache` drift diff),
  citations, and a human-review queue. Advisory by default; `--gate` opts into CI failure.
  Structurally separate schema/shelf from the deterministic layer. `hotato[judge]`. `docs/RUBRIC.md`.
- **Deterministic simulation at scale.** `scenario.v1` + `hotato simulate` render a scripted
  caller into a byte-stable simulated conversation (origin=simulated, never conflated with real;
  bad sims marked SIMULATOR_INVALID). `hotato simulate --matrix` expands a variation matrix and
  runs it in parallel, reproducible across worker counts, with pass@1/pass@k/pass^k reliability
  (Wilson CI).
- **Drive-a-call.** Real Twilio (TwiML scripted caller) and Vapi call origination wired into
  `run_scenario`, credential- and egress-gated; recordings flow into the existing capture path.
  `docs/DRIVE-A-CALL.md`.
- **Self-hosted team workspace (`hotato serve`).** A local web application over the fleet
  registry with five views (release readiness, scenario matrix, conversation inspector, failure
  clusters, production health), token auth, an append-only audit log, read-only, zero external
  calls. `docs/WORKSPACE.md`.
- **Suites & releases.** `hotato suite run` executes a suite of conversation-tests into the
  registry and gates on the suite's `inconclusive_policy`; `hotato release compare A B` gives
  digest-exact per-dimension deltas and new-vs-fixed. Plus `hotato scenario init/validate`.
- **Self-host deployment.** A container + `docker compose` (optional local Ollama judge profile)
  that runs the whole platform in your own cloud/VPC with zero external calls on the default path,
  plus a zero-egress verification script and the zero-migration promise. `docs/SELF-HOST.md`.
- **Conversation QA Foundation reference agent + benchmark.** A 375-run reference agent
  (25 scenarios x caller behaviors x environments x repetitions, offline) and a five-part
  benchmark proving simulation validity, outcome-grounding, assertion determinism, report
  reproducibility, and failure-to-regression promotion. `examples/reference-agent/`.
- **`inconclusive_policy`** (report | fail | refuse) so a suite can make INCONCLUSIVE gate CI.
- **Unified report** now carries timing + transcript + trace + assertions + reliability + the
  conversation-artifact provenance in one file.

### Changed
- **Positioning.** Hotato is now the open-source, self-hosted conversation-QA system for voice
  agents. The deterministic turn-taking engine is the crown-jewel Conversation dimension within
  the suite, not the whole product. README, CLI help, `__init__`, llms.txt, server.json, CITATION,
  and pyproject unified to one definition (guarded by a positioning-lockstep test).
- The 8-entity data model (agents / releases / suites / scenarios / runs / conversations /
  evaluations / reviews + assertion_runs) migrated additively into the fleet registry,
  concurrency-safe.

### Security
- The rubric judge HTTP paths install the hardened, credential-stripping redirect opener (with
  the SSRF re-check) before any request, so a hosted-judge endpoint cannot exfiltrate the API key
  via a cross-host redirect.

### Fixed
- Concurrent `Registry()` construction on a fresh database no longer deadlocks (the CI-hang class),
  via autocommit + retry + `INSERT OR IGNORE`.
- Reliability data supplied without an assertions envelope is never silently dropped.
- The source distribution now imports on Python 3.9-3.11 (two 3.12-only f-strings
  rewritten) and ships the full self-host deployment bundle (Dockerfile,
  `docker-compose.yml`, `deploy/`), so `pip download hotato` extracts to a complete,
  buildable self-host tarball.

## [1.2.0] - 2026-07-12

### Added
- **`hotato investigate` -- one call to a CI-ready contract.** Takes a local
  dual-channel WAV or a provider `--stack`/`--call-id` and, in one guided flow,
  pulls or opens the audio, authenticates the capture origin
  (frozen-regression / provider-pulled / operator-asserted-local), runs the
  channel-eligibility gate, ranks candidate moments, then `investigate label
  <ref> --expect yield|hold` mints a signed label-record and builds a portable
  signed contract plus the exact CI verify and recapture commands. Reuses only
  shipped primitives; never fabricates a label or a verdict.
- **`hotato assert` -- a deterministic assertion DSL.** Five no-model, offline,
  byte-stable assertion kinds over the conversation: `phrase` (regex on the
  transcript, with absent/compliance mode), `pii` (ssn/card-Luhn/email/phone
  detectors with a `must_not_leak` gate and a redacted-transcript artifact that
  never echoes the raw value), `policy` (named, versioned offline rule packs),
  `tool_call` (name/args/order/count/never-before checked against the
  `voice_trace.v1` spans, not the transcript), and `outcome` (task success as
  all-of/any-of deterministic predicates). Every result carries its `kind` and
  `deterministic` flag; the summary splits deterministic vs judge counts and by
  construction emits no blended `overall_score`. Embeddable in a contract so
  `contract verify` gates on a failing assertion, reported separately from the
  timing verdict. New `docs/ASSERTIONS.md`.
- **Signed label-records + Ed25519 signing (`[sign]` extra).** A human label is
  now a signed `label-record.v1` bound to the exact audio, not an inference; the
  opt-in `[sign]` extra adds asymmetric Ed25519 attestation, with HMAC kept as a
  separately-named shared-secret tier.
- **Opt-in `[transcribe]` extra (faster-whisper).** A transcript layer that is
  context only and never alters the timing score.
- **Copy-paste CI configs** for GitLab, Jenkins, Azure DevOps, and CircleCI in
  the docs (alongside the existing GitHub Actions gate).
- **`--notify URL` webhook on `sweep` and `hotato fleet run`.** Opt-in,
  repeatable, off by default: when the run finishes it POSTs one JSON summary
  (counts, the top candidate moments -- id, kind, timing numbers only -- and
  local artifact paths, plus a one-line `text` field a Slack incoming webhook
  renders directly) to each URL. No audio, no credentials, no transcript text
  ever leaves the machine through it. A non-http(s) URL is refused before any
  network attempt (exit 2); once sent, delivery is fail-open -- a down or slow
  webhook logs one stderr warning and never breaks the run. New module
  `src/hotato/notify.py`; documented in `docs/EGRESS.md` and the README.
- **`hotato fleet trend`.** Reads the local fleet SQLite registry and writes
  one self-contained HTML page: per-agent talk-over and time-to-yield trend
  lines (p50/p95 per day), candidate moments discovered over time, and
  experiment outcomes (improved/inconclusive/refused). Offline, zero external
  assets, hand-rendered inline SVG in the same house style as the sweep
  dashboard. A day with no measurements gets no point; a series with fewer
  than two days of history is reported plainly as "not enough history to
  trend" rather than a faked or interpolated line. New module
  `src/hotato/fleet/trend.py`; documented in the README.

### Changed
- **HTML report template: deduped boilerplate, no scoring change.** The same
  determinism/reproducibility/ceiling/no-accuracy-score story used to be
  restated 4-5 times across a header line and three footer paragraphs; it is
  now one Method line. The stamped out-of-scope negation bullet list (no
  speaker ID, no diarization, no STT, no emotion) is now one link to the
  canonical explanation. The thresholds table is now a single collapsed
  `<details>` block rather than an always-open section. The analytics rollup
  now renders after the per-event cards it aggregates (previously before them),
  and only once a page has at least 3 events. Every measured number and event
  datum on the page is unchanged; this is layout and copy only.
  `src/hotato/report.py`, `docs/REPORTS.md`.

### Fixed
- **Fleet registry: concurrent construction no longer deadlocks (was a CI hang
  on Python 3.11/3.12).** Two threads or processes opening a `Registry` on the
  same fresh `fleet.db` at once raced on the schema-init writes: `PRAGMA
  journal_mode=WAL` needs a brief exclusive lock and is not covered by the
  connect busy timeout, so the loser could raise `database is locked`, and the
  check-then-seed of the `meta` schema_version row could raise a `UNIQUE`
  `IntegrityError`. The connection now opens in autocommit
  (`isolation_level=None`) so the manual `BEGIN IMMEDIATE` in
  `JobQueue.enqueue`/`claim` is the sole, version-stable transaction control --
  removing the implicit-transaction interaction whose timing changed across
  CPython 3.11/3.12; the idempotent init sequence retries locked/busy with
  bounded backoff; the schema_version seed is now `INSERT OR IGNORE` and the
  additive column migration tolerates a concurrent duplicate add. `JobQueue`
  writes retry the same way. Batch candidate reclustering
  (`FleetAPI.recluster_agent`) now wraps its per-candidate rewrite in an explicit
  `BEGIN IMMEDIATE`..`COMMIT`, so it stays all-or-nothing under autocommit instead
  of committing each row individually. The concurrency regression test's worker
  threads are now daemons, so any future regression fails fast instead of a leaked
  non-daemon thread hanging the run. `src/hotato/fleet/registry.py`,
  `src/hotato/fleet/jobs.py`, `src/hotato/fleet/api.py`,
  `tests/test_fleet_jobs_concurrency.py`, `tests/test_fleet_recluster_atomicity.py`.

### Security
- **Evidence kernel hardened (external review).** A forged, altered, or
  wrong-key manifest/attestation signature can no longer reach the signed tier
  (it is refused, never silently downgraded); the scorer pin now covers the real
  scorer bytes and refuses on mismatch; a suspected channel swap or crosstalk
  yields advisory candidates but a null verdict and a refused contract until the
  mapping is confirmed. A temporal precommit + replay ledger binds recapture
  receipts. The 19-finding robustness audit is closed and the FIFO/blocking-open
  hang class is eliminated with an AST lint that fails CI on any new unguarded
  external open.

## [1.1.1] - 2026-07-11

Documentation consistency patch.

### Fixed
- Corrected the MCP tool count in the README and llms.txt: the MCP server
  exposes the `voice_eval_run` scorer plus eleven fleet tools (twelve total);
  the README/llms.txt still said "eight fleet tools" after three read tools
  (`candidate_inspect`, `experiment_status`, `experiment_create`) were added in
  1.1.0. `docs/MCP.md` was already correct.
- Added a release-guard test that fails on any wrong spelled tool count in a
  human doc, not only the "one tool" undercount.

## [1.1.0] - 2026-07-11

Guardian/Fleet build-out. Completes the self-hosted control plane over the
evidence kernel per the definitive overhaul plan: the automatic
failure-to-fix loop, capture-receipt attestation, batch discovery, privacy
controls, and an honest trust headline are now wired end to end. Always
recommends, never auto-deploys.

### Added
- **Bounded experiment engine.** `hotato fleet experiment propose` generates a
  catalogue-driven, bounded variant set (baseline + lower/higher/adjacent/
  two-parameter, capped ~6), each with an expected-effects block stated before
  execution; `FleetAPI.experiment_run_all` runs each as a manifest-bound clone
  trial and Pareto-ranks the eligible ones over visible components (no blended
  "Hotato score"). A unified, versioned typed parameter catalogue backs it.
- **Capture-receipt attestation is emitted, not just verified.** The clone
  runner signs a per-fixture capture receipt bound to the trial nonce + decoded
  PCM; with a signing key present a clean fresh recapture now reaches the
  ATTESTED tier ("PAIRED FRESH-RECAPTURE IMPROVED"). Without a key it stays
  operator-asserted, never silently upgraded.
- **Batch discovery + cross-call clustering.** `hotato fleet run` ingests and
  discovers a set of recordings, clusters candidate shapes across calls to fill
  the recurrence / novelty / covered-by-contract ranking components, and
  advances a durable watermark. Never auto-labels.
- **Idempotent jobs.** ingest / discover / experiment now record leased,
  idempotent jobs, so a duplicate webhook, scheduler retry, or worker crash
  converges on one logical result.
- **One-click contracts + high-stakes.** `hotato fleet contract create
  --from-candidate` labels a reviewed candidate and mints + registers a real
  failure contract; `--high-stakes` marks it, making the canary gate and the
  private benchmark's high-stakes counts real.
- **Privacy controls, wired.** `hotato fleet retention` attaches a retention/
  consent policy; `hotato fleet delete` removes audio and leaves a durable
  deletion receipt (a legal hold blocks it); `hotato fleet redact` produces a
  DERIVED redacted copy (new PCM hash + parent lineage), never the original
  evidence. Reports gained an audio-reference mode that references audio by
  hash instead of inlining PCM.
- **`hotato fleet experiment approve`** records a human approval decision
  (recorded only; never deploys). **`hotato synth`** generates deterministic
  synthetic perturbations of a real recording as a SEPARATE synthetic axis.
- **Optional label-suggestion review assistant** (plan §12): abstains on any
  uncertainty and is advisory only; a human label is always required to promote
  a contract.
- **MCP** gained `candidate_inspect`, `experiment_status`, and
  `experiment_create`; every fleet-tool response now carries a uniform
  evidence-status / refusal / artifact-digest / pending-action envelope.
- **New registry entities** (contract sets, deployment receipts, attestations,
  variants, watermarks, per-recording retention/PII) and a signed trial
  manifest (wheel hash, adapter identity, required yield/hold lists, capture
  plan).
- **Supply chain**: SBOM generation (per-extra profiles) wired into release CI,
  build-provenance attestation, and a reproducible-build hash check; PyPI
  Trusted Publishing documented as the default path.

### Changed
- **Trust headline is honest under leakage.** Cross-channel leakage now cautions
  whenever the suspected leaked component would alter the receiving channel's
  activity mask (onset / active frames / talk-over), closing a gap where a
  verdict-changing leak still read clean. "safe to scan" is now
  "eligible for scan" (eligibility, not a safety guarantee).
- **Claim contracts.** A machine-readable evidence-language table governs public
  claim phrases; cards fail closed if a rendered claim exceeds the evidence tier
  it earned, and the copy lint enforces the same table.

## [1.0.1] - 2026-07-11

Evidence-integrity hotfix. An external audit of 0.10.0 found several paths where a
green artifact could be produced from an input that was not what it claimed. Each
is now closed and covered by a release-blocking adversarial test
(`tests/test_audit_evidence_integrity.py`):

### Fixed
- **Contract media binding.** A signed contract stayed `authenticated` after its
  bundled `audio/event.wav` was replaced (fail could become pass). The bundled
  clip's raw and decoded-PCM hashes are now bound into the signed subject and
  rechecked at `contract verify`; a swapped recording is `tampered`,
  not authenticated, and not passing.
- **Capture receipts are verified.** `fix trial` / `fleet experiment` no longer
  treat any nonempty receipts object as runner-attested. Each receipt is verified
  against the after-side decoded PCM and bound to the trial id + nonce; a missing,
  forged, wrong-key, wrong-trial, or wrong-PCM receipt is refused, never a silent
  downgrade to green.
- **Operator-asserted is not fresh recapture.** A paired before/after whose
  recapture origin is only operator-asserted renders a qualified headline and no
  green accent; the "fresh-recapture" green is reserved for a runner-attested,
  signed, hold-guarded result.
- **Fleet requires a real improvement and honors `--min-n`.** `experiment run`
  now uses the same fail-closed comparison `fix trial` uses: at least `--min-n`
  previously-failing fixtures, at least one now passing, no regression. An
  all-pass-before/all-pass-after battery is inconclusive, never improved.
- **Precommitted trial manifests.** New `hotato fleet experiment create` pins the
  complete fixture universe from the committed battery before any after-side
  capture; `experiment run --manifest <digest>` consumes it and refuses a
  before/after that drops a fixture, so the universe cannot be cherry-picked to
  the results.
- **Opposite-risk (hold) guard.** A yield-directed improvement with no
  previously-passing hold guard is disclosed on the headline ("no hold guard
  submitted") and cannot reach the attested tier; a hold guard that regressed
  caps the evidence at none.
- **Fleet label integrity.** Label ids derive from the full candidate id (two
  candidates from one recording no longer collide and overwrite a human
  decision); a label for a nonexistent candidate is rejected (exit 2).
- **`start --stereo` shows no verdict before a human label.** An unlabeled
  candidate reports only raw timing (onset, frame, boundary sensitivity); a
  yield/hold verdict appears only after `--label`.
- **Adapter capability honesty.** Adapters no longer advertise `run_scenario` /
  `capture_result` capabilities that raise `NotImplementedError`; discovery
  distinguishes "needs credentials" from "not implemented."
- Documentation and test-collection consistency (MCP tool inventory; installed
  `pytest` entry point).

## [1.0.0] - 2026-07-10

First stable release. The evidence kernel and the Guardian/Fleet control plane are
feature-complete, adversarially audited, and fix-verified; the envelope, contract,
evidence-vector, trial-manifest, capture-receipt, and attestation schemas are
stable and additive. Same surface as 0.10.0, promoted to 1.0.0 to commit to the
public API. External, independently-attested proof is not yet published; the
evidence a Hotato artifact claims is always bounded by its inputs.

## [0.10.0] - 2026-07-10

### Added
- **Guardian/Fleet.** A private, self-hosted control plane over the evidence kernel.
  `hotato fleet` (init/agent/ingest/discover/review/label/experiment/status): a
  workspace-scoped registry with no product-level agent cap, a content-addressed
  artifact store with lineage, an idempotent leased job queue, and a Guardian loop
  that recommends but never auto-deploys.
- **Recompute-from-audio proof gate.** `fix trial` pins an immutable trial manifest
  (scorer + one policy + the complete fixture universe + per-fixture onset/expect/
  stimulus) and re-derives every verdict from on-disk audio. It refuses verdict
  tampering, same-PCM re-encodes, dropped fixtures, and unrelated-stimulus swaps; a
  green paired proof requires the evidence tier to reach PAIRED.
- **Evidence vector + lattice.** The public tier of any artifact is the weakest tier
  its required dimensions allow (a minimum over an inspectable vector, never a blended
  confidence percentage). Cards, reports, CLI, and JSON consume it.
- **Capture receipts** (machine-verified fresh recapture vs operator-asserted) and
  **contract authenticity** (canonical digest + detached attestation; a repacked
  loosened-policy bundle is reported tampered, not authenticated).
- **Boundary sensitivity** per event (onset frame, effective onset, decision margin,
  boundary_sensitive), derived in hotato's layer with the vendored engine kept
  byte-identical to upstream.
- **Honest trust headline**: any verdict-changing warning forces "scan with caution";
  explicit three-state input health; leakage judged against the receiver's VAD gate.
- **Evidence-tier-aware rendering + SVG accessibility**; **deterministic synthetic
  perturbations** (kept on a separate axis from real evidence); **privacy/retention/
  redaction**; a **stack adapter capability protocol** with an offline mock loop.

### Changed
- Standalone `verify` on envelope-only input now reads as an unverified envelope
  comparison, never a green paired proof.

### Release integrity
- Version lockstep now gates llms.txt, server.json, and CITATION.cff; offline SBOM
  generator; all GitHub Actions pinned by immutable SHA.

## [0.9.0] - 2026-07-10

### Added
- **`hotato trust` now measures cross-channel leakage and low signal level, two
  input defects that previously passed silently as "safe to scan".** A red-team
  found that symmetric echo bleed at roughly `-40 dB` flips a downstream timing
  verdict (talk-over 400 ms to 1050 ms in the reproduced case) while `trust` still
  reported `scorable: true`, `safe to scan`, and no warning, because crosstalk was
  judged only by whole-clip echo coherence -- a single best-lag cosine that
  unrelated activity elsewhere in the call dilutes below the bar.
  - A new `crosstalk_risk.leakage_db` (with `leakage_direction`) reports the level
    of a consistent, attenuated, delayed COPY of one channel found on the other.
    It is measured from the per-frame level ratio of the copy, which a real leak
    holds constant across every frame the source speaks, so it survives the leak
    being loud enough to re-trigger the other channel's own detector -- exactly
    the regime that breaks the verdict and the one coherence misses. At or above
    `-40 dB` (calibrated to the reproduced break point) the copy is flagged
    (`crosstalk_risk.suspected`), a warning is raised, and the recommendation is
    downgraded to `scan with caution`. The threshold was benchmarked against every
    clean dual-channel fixture in the corpus (12 real recordings and 7 synthetic):
    none carries a consistent copy above `-50 dB`, so none is flagged, and all
    still read `safe to scan`.
  - A `signal level very low` warning is raised when even the loudest channel
    peaks below `-30 dBFS`, the band where turn timing can be under-measured
    downstream while every scorability gate still passes.
  - Both are additive and DISCLOSURE-ONLY: `scorable`, the not-scorable reason
    chain, and the exit code are unchanged. `trust` adds signals and states its
    limits; it never silently changes what passes. `schema_version` stays `"1"`.
    See `docs/TRUST.md`.
### Changed
- **`hotato fix trial`'s provenance guard now verifies identity, it does not
  trust the envelope.** An external red-team of 0.8.0 showed the guard trusted
  the `audio_provenance` JSON: a digest string was compared for equality and
  nothing else, so a hand-written envelope (valid-looking digests, no audio),
  a non-hex or absurd-metadata block, a header-only byte flip (decoded audio
  unchanged), a cherry-picked after set, or a frozen hold could all still reach
  `improved`. The guard is rebuilt around one rule: an `improved` verdict is
  never reachable on unverifiable evidence.
  - **Validate before trusting**: every `sha256` / `pcm_sha256` must be 64-char
    lowercase hex; each side's `sample_rate` / `num_samples` must be plausible;
    the top-level digest must be consistent with the per-side digests it claims
    to combine. A malformed block is UNKNOWN (`inconclusive`), never "a distinct
    recording".
  - **Recompute when the audio is present**: the raw and decoded-PCM sha256 are
    recomputed from the file next to the envelope at trial time; a digest that
    disagrees with the bytes on disk is `refused`
    (`refusal_kind: recompute_mismatch`).
  - **Unverifiable is never `improved`**: a well-formed identity hotato could
    not recompute (the audio was not present) downgrades to `inconclusive` with
    the reason that a fix claim requires provenance hotato can recompute. This
    closes the decisive forgery -- hand-written envelopes with no files.
  - **Compare DECODED PCM, not raw bytes**: identical decoded audio before vs.
    after is the same conversation re-scored (`refused`), so a header-only edit
    or a trailing-byte append can no longer disguise a re-score as a recapture.
    When a side records no `pcm_sha256` the check falls back to the raw digest
    AND marks the fixture unverified.
  - **Completeness**: every before target and hold must have an after
    counterpart; a required only-before fixture is `refused`
    (`refusal_kind: incomplete_after`) with the omitted list.
  - **Holds get the same guard as targets**: a still-passing hold with frozen
    (re-scored) audio is now `refused`, not silently accepted.
  - **`--min-n` is echoed in every surface** (text, JSON, HTML) so a lowered
    floor is always visible.
  - `hotato verify`'s envelope rollup additively reports
    `unpaired.only_before_required` (before targets / holds dropped from the
    after set); the flat `only_before` / `only_after` lists are unchanged.
  - Docs (`docs/FIX-TRIAL.md`, `docs/RECAPTURE.md`) updated to describe the
    hardened guard exactly. No new claim is made about attacker-proofing an
    offline tool a user fully controls; the guard makes the honest-but-motivated
    failure modes impossible or loud, recomputes what can be recomputed, and the
    report states exactly what was and was NOT verified.
- **The apply receipt now renders beside the verdict, and a nested `CLAIM`
  can no longer read as a pass under a red parent.** The same red-team found
  two remaining honesty gaps in the rendered report itself, independent of
  the provenance guard above:
  - **Apply receipt**: `hotato fix trial` never calls `apply.create_clone`,
    so `apply_dry_run` is always `True` and `apply_created` /
    `apply_applies_change` are always `False`, on every verdict including
    `improved` -- but the rendered report never said so; a green trial from
    an unapplied patch looked identical to one where the change was known to
    be live. `apply_dry_run` / `apply_created` / `apply_applies_change` /
    `apply_receipt_note` are now top-level JSON fields (not just nested
    inside `apply`), a text line right under the header, and pills plus a
    header sentence in the HTML `<header>` block, on every run.
  - **No positive claim under a failed parent**: `hotato verify`'s nested
    `CLAIM` line inside a fix-trial report could read `CLAIM: ... This
    improvement COINCIDES with your change` even when the outer fix-trial
    verdict was `inconclusive` or `refused` (a provenance or completeness
    issue downgraded the outer verdict, but the inner verify claim was
    unaware of it) -- a cropped screenshot of just that block looked like a
    clean pass. `verify.render_text` now takes an optional `superseded_by`
    verdict; `hotato fix trial` passes its own verdict whenever it is not
    `improved`, and a claim that would read "supported" is tagged `CLAIM
    (SUPERSEDED BY {VERDICT})` with a one-line restatement, in both text and
    HTML.
  - **Docs**: `docs/FIX-TRIAL.md` and `docs/RECAPTURE.md` each gained a
    "What this does not stop" section: fabricated-but-freshly-captured
    stimuli, a repacked contract with a loosened policy (manifest integrity
    is not authenticity), resample/codec/gain transforms of the same call
    (a known PCM-identity residual), and that signatures are not
    implemented. None of this is new attacker-proofing; it is stating
    plainly what a green result does and does not establish.

## [0.8.0] - 2026-07-10

### Fixed
- `hotato connect` crashed on Windows with `AttributeError: module 'os' has
  no attribute 'fchmod'` when storing credentials. `os.fchmod` is POSIX only;
  `tempfile.mkstemp` already creates the file owner-scoped, so the call is
  now guarded. Found the same hour by the new cross-OS CI matrix, on its
  first run.


### Added
- **Fresh-capture provenance guard for `hotato fix trial`**: every run
  envelope now records an `audio_provenance` block per event (a streamed
  sha256 of the exact audio bytes scored, plus sample rate and frame count;
  additive, `schema_version` stays `"1"`). `hotato fix trial` compares this
  identity, before vs. after, for every fixture the `improved` claim rests
  on: an identical digest (the after run re-scored the SAME recording the
  before run scored, just under a different threshold) downgrades the
  verdict to `refused` (the same exit code `3` `hotato apply`'s own refusal
  uses); a digest missing on either side (an older envelope, or one built by
  hand) downgrades to `inconclusive`, never assumed fresh. Distinct, known
  digests proceed exactly as before. This byte-identity guard blocks literal
  byte-for-byte reuse of the same recording passed off as a fix; it does not
  establish conversational freshness, authenticate envelope contents, pin
  scoring policy, or detect a transformed export of the same call -- a
  header-only edit or trailing-byte append still produced a distinct raw
  digest at this stage and could pass. (Closed in `[0.9.0]` below by
  comparing decoded PCM, not raw bytes.) See
  `docs/FIX-TRIAL.md#fresh-capture-provenance-guard-a-re-score-is-never-a-fix`
  and `docs/RECAPTURE.md#how-hotato-tells-a-recapture-from-a-re-score`.
- **Report-facing claim-language cautions**: `hotato contract verify` now
  prints, in every text and HTML render, "This result re-measures stored
  evidence. It does not test the current agent." `hotato fix trial`'s
  audio-provenance section now prints a matching provenance/revision
  caution wherever that section renders (an `improved` verdict, or a
  `refused`/`inconclusive` one the fresh-capture guard itself downgraded).
  Both strings are drawn from a new claim-language table -- which evidence
  you have, what it accurately lets you say, and the common overclaim it
  does not support, for five levels of evidence from a historical contract
  alone up to a production rerun after deploy -- and new audio-handling
  rules covering what raw call audio may contain, why redaction does not
  remove spoken content, and an audio-free evidence summary to prefer when
  sharing proof without the recording. See
  `docs/RECAPTURE.md#claim-language-what-each-kind-of-evidence-lets-you-honestly-say`
  and `SECURITY.md#audio-handling`.

## [0.7.2] - 2026-07-10

### Fixed
- `hotato contract pack` refuses a bundle containing any symlink (file or
  directory) instead of silently following it. A planted link could
  previously ship bytes from OUTSIDE the bundle inside the archive (for
  example a linked secret file). A packed bundle is now self-contained by
  construction; copy real files into the bundle instead of linking them.
  Found by external diligence probing the published packages.

## [0.7.1] - 2026-07-10

### Fixed
- `hotato contract unpack --force` no longer deletes the existing output
  directory before the archive has proven valid. In 0.6.0 and 0.7.0, a
  corrupt or hostile archive combined with `--force` destroyed the
  directory the user asked to replace and then failed. The destination is
  now touched only on the success path, after every guard and the full
  extraction into the temporary directory have passed. Found by external
  diligence against the published package; regression-tested with the
  exact reproduction.

## [0.7.0] - 2026-07-09

### Added
- **`hotato explain`, root cause by layer without guessing**: reads the
  evidence a run already produced (score results, fix plans, trust reports,
  contract bundles, attached voice traces) and emits an attribution per
  failure: the likely layer (turn-taking taxonomy: failure layer, type,
  confidence, fixability, opposite risk), the evidence for and against it,
  the explicit unknowns (for example, no client-side playout trace attached),
  and one safe next action. When the evidence cannot support an attribution
  (an unlabeled candidate, a not-scorable input, conflicting signals) it
  REFUSES with the reason instead of guessing. Text, `--format json`
  (schema `hotato.explain.v1`), and HTML report output. Explain reports
  timing evidence; it does not prove root cause and does not infer intent.
- **`hotato fix trial`, one command from candidate fix to before/after
  proof**: composes the shipped primitives (`apply --clone`, the verify
  battery, contract verification, and the opposite-risk guardrails) into a
  single fail-closed trial: baseline on the recorded failure, apply the
  candidate change in a clone (production config is never touched), re-run,
  and check neighbouring and opposite-risk cases. Verdicts: improved
  (exit 0), regressed (exit 1, forced by ANY fixture or opposite-risk
  regression even when everything else improved), inconclusive (exit 3,
  refused rather than softened). The report embeds the explain attribution
  for the failure under trial.
- Operator-grade capture depth for LiveKit and Pipecat in the starter
  templates and docs: where turn-taking configuration lives in each stack
  and how to capture per-party audio for scoring.

### Fixed
- `hotato contract unpack` now treats every archive as hostile input:
  rejects path traversal (including backslash and drive-letter forms),
  symlinked and encrypted members, duplicate member names, members not
  declared in the manifest, oversized decompression (512 MiB default,
  `--max-bytes` / `HOTATO_CONTRACT_MAX_UNPACK_BYTES` override, enforced
  against actual streamed bytes, not just declared metadata), and
  compression-ratio bombs. Extraction stays atomic: a refused archive
  leaves nothing behind. `pack` cross-platform byte determinism is now
  explicit rather than incidental.

## [0.6.0] - 2026-07-09

### Added
- **`hotato contract create/verify/inspect/pack/unpack`, the portable failure
  contract**: turns one real call moment into a self-contained `<id>.hotato/`
  bundle -- `contract.json` (schema `hotato.contract.v1`), the (clipped) audio,
  frame-level timing evidence, an input-health (trust) report, a shareable SVG
  card, a CI policy, and the exact replay/CI commands. `create` wraps the SAME
  round-trip scorability guarantee `fixture create` gives (via
  `--from-candidate FILE#N`, `--stereo`, `--caller`+`--agent`, or the opt-in
  `--mono --diarize` path): a not-scorable moment or a mono recording is
  refused with the reason (exit 2) and no bundle is written; the
  diarized-mono path never silently upgrades an indicative-only verdict, and
  reports frame-level evidence as unavailable rather than fabricating
  it. `verify` re-scores a contracts directory (or one bundle) against each
  contract's own recorded policy and is the CI gate: exit 0 every contract
  passes, 1 a regression, 2 a usage error; emits text/JSON/HTML/JUnit.
  `inspect` prints one contract. `pack`/`unpack` round-trip a bundle through
  one deterministic single-file `.hotato.pack` archive with a sha256 manifest
  checked on unpack (a corrupted or tampered archive is refused, exit 2,
  nothing partial left behind). `hotato card` also renders a contract
  directly (kind `voice-turn-taking-contract`). Redacted by default (a
  candidate ref / source recording name is hidden unless
  `--include-identifiers`); no call ids, paths, or transcript text in any
  artifact. New module `hotato.contract`, new schema
  `schema/contract.v1.json`, docs `docs/CONTRACTS.md`.
- **`hotato trace ingest/attach/export`, the voice-trace observability
  bridge**: `ingest --otel FILE --out voice_trace.jsonl` parses either a
  standard OTel JSON export (`resourceSpans`, best-effort span/event
  flattening) or hotato's own documented OTel bridge JSONL into schema
  `hotato.voice_trace.v1` (caller/agent audio activity, TTS cancel/stop, ASR
  partials, tool calls, ...). `attach BUNDLE --trace voice_trace.jsonl`
  writes the trace into `<bundle>/traces/voice_trace.jsonl` and re-renders
  `evidence/timeline.html` with the trace's events drawn as a scale-aligned
  row, reading the bundle's OWN `evidence/frames.jsonl` and `contract.json`
  back in -- it never re-runs the VAD or diarizer, so it works on a
  diarized-mono bundle (no frame-level evidence) without the diarization
  extra installed, noting the missing base timeline instead of
  fabricating one. `export BUNDLE --format otel --out FILE` writes the
  attached trace back out as the same bridge JSONL `ingest` reads, so
  `ingest -> attach -> export -> ingest` round-trips the identical spans.
  The evidence page states findings plainly -- "Evidence suggests TTS
  cancellation delay: cancel requested at 2.60s, audio stopped at 2.90s
  (delta 0.30s)." -- always followed by "Hotato does not prove root cause."
  and an explicit "Unknowns: no client-side playout trace was attached."
  line. Redacted by default (call id, agent id, ASR transcript text). New
  module `hotato.trace`, new schema `schema/voice_trace.v1.json`, docs
  `docs/TRACE.md` and `docs/OTEL.md`.
- **`hotato run --mono call.wav --diarize`, the opt-in, quality-gated
  mono-scorability front-end**: a single-channel (mixed) recording -- until now
  the hard coverage wall, rejected as not scorable -- becomes scorable by running
  an off-the-shelf speaker diarizer over the mono to recover who was active when,
  reconstructing two caller/agent tracks, and feeding the EXISTING dual-channel
  scorer (zero engine edit). The two-channel path stays the gold reference; this
  widens coverage, honestly labeled. A pluggable **diarizer-backend seam**
  (mirroring the neural-VAD seam) ships three backends behind `--diarizer`:
  `pyannote` (local, offline, CPU-viable, default; `[diarize]`), `sortformer`
  (NVIDIA NeMo, local/GPU, best self-hostable on telephone;
  `[diarize-sortformer]`), and `pyannoteai` (HOSTED, best absolute, requires
  `--egress-opt-in`; `[diarize-hosted]`). A **real per-file confidence gate**
  (extending `trust.py`'s scorability model) reads six signals -- speaker count,
  per-speaker activity, mean segmentation posterior, embedding cluster-separation
  margin, overlap ratio, segment churn -- into a `separation_confidence` and a
  tier: `high` scores normally (labeled `diarized-mono`), `low` scores but stamps
  `indicative_only` and fires NO SLA gate, `refuse` is not scorable (exit 2).
  Caller/agent assignment reuses the floor-dominance heuristic to PROPOSE a
  mapping stated as an assumption, overridable with `--caller-speaker` /
  `--agent-speaker`; a balanced mapping downgrades to indicative. On this path
  `signals.echo` / crosstalk is definitionally N/A (two slices of one microphone)
  and the echo gate never fires. `hotato trust --stereo mono.wav --diarize`
  reports the separability tier (high/low/refuse) WITHOUT scoring. No silent
  fallback anywhere: a missing extra / token / model raises a clean
  `BackendUnavailable` (exit 2) and NEVER scores raw mono. Honesty invariants:
  the default path (no `--mono`/`--diarize`) stays byte-identical (a mono file is
  still rejected as today), and a diarized-mono verdict is never presented as
  equivalent to a true dual-channel measurement. New module `hotato.diarize`
  (`DiarizationResult`, the backend registry, `reconstruct_tracks`,
  `separation_confidence`, `assign_speakers`, `prepare_diarized_mono`, the
  pyannote/sortformer/pyannoteai adapters, and a hermetic stub backend); new
  `--mono`/`--diarize`/`--diarizer`/`--caller-speaker`/`--agent-speaker`/
  `--egress-opt-in` flags on `hotato run` and `--diarize`/`--diarizer` on `hotato
  trust`; documented in `docs/DIARIZE.md`. The `LIMITS.does_not_do` /
  `METHODOLOGY.md` "no diarization" framing is superseded: two channels is the
  gold reference; mono is scorable via the opt-in, quality-gated front-end,
  labeled indicative below the bar. Speaker IDENTIFICATION is still out of scope
  (a diarizer assigns anonymous SPEAKER_00/01; it never says who a person is).
- New optional extras `[diarize]`, `[diarize-sortformer]`, `[diarize-hosted]`
  (the `[diarize]` path raises the effective Python floor to >=3.10; the stdlib
  core stays >=3.9). Dependency licenses are logged in `docs/DIARIZE.md` and
  carried in the envelope's `diarization.licenses` block (pyannote-audio MIT;
  community-1 weights CC-BY-4.0; Sortformer streaming v2 CC-BY-4.0 -- the offline
  v1 is CC-BY-NC and is never shipped).
- **`hotato card INPUT[#REF] --out card.svg`, a shareable card from any hotato
  result**: renders a DETERMINISTIC, stdlib-only, 1200x630 SVG with NO external
  resource (no font, image, stylesheet, script, or link; all color inline), so
  it drops straight into a PR, an issue, or a slide and looks the same forever.
  Four kinds are auto-detected: a **talk-over** candidate and a **false-stop**
  candidate (from a `sweep`/`analyze` candidate ref `FILE#N`), the
  **threshold-funnel** fix plan (`decision: do_not_tune_single_threshold` -- the
  hero card: "NO SINGLE THRESHOLD CAN FIX THIS", `fix class: engagement-control`),
  and a supported **verify** rollup ("FIX VERIFIED WITHOUT BREAKING
  BACKCHANNELS"). Every card names the MEASURED timing moment and never a verdict
  about intent, and carries no accuracy number. **Redacted by default**: a call
  id, a filesystem path (only a basename is ever shown), and a vendor recording
  name are hidden unless `--include-identifiers`. Exit 0 written / 2 bad input.
  New module `hotato.card`; three commit-ready assets under
  `docs/assets/cards/` regenerated by `scripts/render_card_assets.py`; documented
  in `docs/CARDS.md`.
- **`hotato start --demo`, the guided, credential-less first run**: one command,
  no account, no network. It sweeps the two bundled real demo calls, writes the
  sweep result (`hotato-sweep.json`), a self-contained HTML dashboard
  (`hotato-sweep.html`), and the threshold-funnel card
  (`hotato-no-single-threshold.svg`), then turns one real missed-interruption
  candidate into a demo failure contract (`contracts/demo-missed-interruption.hotato`,
  `--expect yield`) and verifies it immediately -- it fails, so the
  loop is visible end to end: a real failure becomes a
  candidate, becomes a portable contract, and `contract verify` catches it.
  It then prints the exact next commands: promote a candidate into a
  permanent fixture, run those fixtures in CI, re-verify the demo contract,
  and render a card. The `--stack`/`--folder`/`--stereo` modes are
  placeholders in this build and route to `hotato sweep`/`analyze`/`run`.
  Exit 0 done / 2 usage. New module `hotato.start`; documented in
  `docs/START.md`.

### Fixed
- **`hotato.diarize` pyannote 4.x compatibility**: `Pipeline.from_pretrained`
  now tries the `token=` kwarg first and falls back to the removed
  `use_auth_token=` name on `TypeError`, and a new `_unpack_pipeline_output`
  branches on the `DiarizeOutput` object pyannote.audio >=4.0 returns from a
  pipeline call (previously unpacked as a 3.x `(Annotation, embeddings)`
  tuple, raising `TypeError`/`AttributeError` against a 4.x install) so both
  pyannote 3.x and 4.x load and score cleanly. `_embedding_margin` no longer
  divides by a zero norm and fabricates `cos = 0` (read by the confidence
  gate as adequate separation) for a degenerate (zero-norm / non-finite)
  speaker centroid; it now returns `None` -- "no margin available" -- the
  same no-signal result a missing embeddings array already gave.
- **New yield-boundary confidence gate signal (`signals.yield_boundary`)**:
  benchmarked against a real pyannote community-1 backend over the AMI
  corpus (in-repo harness: `tools/bench_diarize/`, dev-only, never shipped),
  the existing six diarization-quality signals measured clean, well-separated,
  stable speakers but were anti-correlated with verdict correctness -- the
  `high` confidence tier reproduced the dual-channel `did_yield` verdict
  LESS often than `low`, concentrated in short-yield, backchannel, and
  sub-second talk-over cases, and present even at DER 0.000, because the
  verdict turns on a sub-250 ms agent-quiet gap that DER's collar and the
  quality signals forgive. The new 7th signal replays the engine's yield
  logic directly over the diarization timelines (no model calls, no
  reconstruction), perturbs the speaker boundaries by +/- 0.25s, and checks
  the verdict survives; a yield resting on a briefer-than-0.5s caller run
  (backchannel-grade) or that flips under the boundary nudge is barred from
  the `high` tier (drops to `low`, indicative-only) even when the other six
  signals look clean. Honest `high` coverage on real material shrinks as a
  result -- that is the point: `high` now requires a boundary-robust
  verdict, not just clean diarization. The embedding-margin signal itself
  measured uninformative on the AMI benchmark (clustered ~0.43-0.52
  regardless of verdict correctness); left as measured, redesign deferred to
  a future gate-recalibration stage rather than tuned blind here.

## [0.5.0] - 2026-07-09

### Added
- **`hotato trust --stereo call.wav`, the input-health "trust doctor" you run
  BEFORE scoring a call**: it inspects one recording and reports whether the
  audio is even SCORABLE, so a bad export (a mono file, a silent channel, a
  swapped channel map, a hot capture) is caught up front instead of producing a
  confident-looking but meaningless turn-taking verdict downstream. The report
  covers per-channel activity (caller expected on channel 0, agent on channel
  1), a possible channel-swap flag (the channel mapped as the caller holding the
  floor far longer than the one mapped as the agent, the reverse of the usual
  pattern), sample rate, duration, clipping (per-channel peak dBFS and full-scale
  fraction), leading silence, crosstalk risk (cross-channel echo coherence), and
  the three scorability checks (separated tracks, enough caller activity, enough
  agent activity), then recommends `safe to scan` or `NOT SCORABLE` with the
  specific reason AND the next step (e.g. `caller channel has no detected speech`
  -> `verify channel mapping or export dual-channel again`). Three input defects
  are not scorable and exit `2` (mono, identical channels, a silent required
  channel); clipping, long leading silence, crosstalk, and a possible swap are
  non-blocking warnings. By construction it NEVER labels intent and NEVER emits a
  turn-taking verdict (no yield/hold, no pass/fail): it answers exactly one
  question -- is this audio good enough to score? Offline, stdlib-only, and
  reuses the existing hardened WAV reader, reference framing, energy VAD, and
  cross-channel echo coherence (no DSP is reimplemented). `--format json` emits
  one agent-parseable report (`kind: "input-health"`; branch on `scorable`, read
  `not_scorable_reason` / `next_step` on a defect). New module `hotato.trust`
  (`trust_report`, `render_text`); new `trust` subcommand in `hotato.cli`;
  documented in `docs/TRUST.md`. Exit codes: `0` safe to scan, `2` not scorable
  or usage error.
- **`hotato apply PATCH_JSON --clone --name NAME`, the guarded, clone-only
  staged apply -- the one command that can mutate external platform state, and
  the most conservative in the codebase**: it reads a `hotato patch` artifact and
  either PRINTS the fresh staging clone it would create (the default, fully
  offline dry run) or, only with `--yes` and credentials, creates a NEW staging
  assistant that is the source config with the patch applied. Five rules hold by
  construction. (1) CLONE-ONLY: there is no production-apply path; a non-`--clone`
  invocation is a clean usage error (`production apply is not supported; use
  --clone to apply to a fresh staging assistant`), and nothing ever `PUT`/`PATCH`es
  the source (the one writing call is a `POST` that creates a NEW assistant).
  (2) REFUSAL-FIRST: a both-axes threshold-funnel patch
  (`do_not_tune_single_threshold`) is REFUSED before anything, printing the exact
  vendor-neutral recommendation (`No config patch will be applied` / `Reason: both
  missed real interruption and false stop on backchannel, one threshold cannot
  safely fix both` / `Recommended: enable or add engagement-control /
  backchannel-aware turn detection`) and exiting a distinct, documented code (`3`)
  so a script can tell "refused by design" apart from a usage error -- the refusal
  is the feature. (3) OPPOSITE-RISK REQUIRED: apply refuses unless `--battery`
  carries BOTH a yield and a hold fixture, so a fix is never applied blind.
  (4) GATED SIDE EFFECT: the default dry run prints exactly the clone it would
  create and the patch it would apply, touching no network; only `--yes` with
  credentials reaches the platform, and the create is the only networked function
  (`apply.create_clone`) -- it reads the source (`GET`), applies the patch to a
  copy, and creates a NEW assistant (`POST`), never mutating the source. (5) NAME
  REQUIRED. Clone-appliable stacks are vapi (`POST /assistant`) and retell (`POST
  /create-agent`); LiveKit/Pipecat keep config in source, so apply points at the
  source edit from `hotato patch`. New module `hotato.apply` (`build_apply`,
  `apply_patch_to_config`, `build_clone_config`, `create_clone`,
  `battery_classes`); docs/APPLY.md; the `apply` subcommand and its `Exit codes:`
  epilog + `hotato describe` manifest entry.
- **`hotato verify --policy hotato.verify.yaml`, the anti-bandaid gate that
  fails a fix which moves one axis while regressing (or never testing) the
  other**: a policy file declares two things and BOTH must hold for verify to
  pass. `target.improve` is the success criteria (the failure the fix set out to
  move) -- a signed number is a required delta, so `talk_over_sec_p95: -0.5`
  means the pooled talk-over p95 must drop by at least 0.5s, and a keyword
  (`decrease`, `increase`, `no_worse`, `no_better`, `unchanged`) states
  direction, so `failed_count: decrease` means fewer fixtures may fail.
  `guardrails` are HARD fail conditions: `max_new_false_yields` and
  `max_not_scorable` cap what a threshold bandaid would silently trade in, and
  `require_hold_fixture` / `require_yield_fixture` refuse to certify a battery
  that does not even test the opposite axis. verify exits 1 unless EVERY
  guardrail holds AND EVERY target is met, so a patch that cuts talk-over by
  making the agent yield to everything meets the talk-over target but trips
  `max_new_false_yields` on the hold fixtures and the whole check fails. The
  guardrails and targets are shown in the `verify.html` proof (a `Policy check:
  PASSED`/`FAILED` headline plus an ok/violated and met/unmet table) and in the
  text and JSON output, reading ONLY the numbers `verify_sides` already measured
  -- nothing is re-scored. The report still states COINCIDENCE, never causation.
  The policy is parsed with the standard library alone (Hotato's core carries no
  third-party runtime dependency, PyYAML included), over the small documented
  subset the shipped `examples/verify-policy/hotato.verify.yaml` uses; an
  unknown key, a wrong-typed value, an empty policy, a tab indent, or a list is
  a clean exit-2 usage error, never a silent misread. Supported target metrics:
  `talk_over_sec_p95`, `seconds_to_yield_p95`, `failed_count`,
  `false_yield_count`. New: `verify.load_policy`, `verify.evaluate_policy`.
- **`hotato verify --out verify.html`, the flagship fix-verification proof as
  one self-contained offline HTML report**: a `.html`/`.htm` path passed to
  `hotato verify --out` now writes a single, zero-external-asset page (any other
  extension keeps writing the proof JSON, unchanged). The page reuses the
  report/analyze house style and reads ONLY the numbers `verify_sides` already
  measured; it re-scores nothing. Its headline is `Fix verification:
  PASSED`/`FAILED`, tied to the SAME honesty bar the text/JSON claim enforces (a
  battery-scale claim needs `--min-n` previously-failing fixtures AND at least
  one now passing AND no regression, so a low-n or regressed battery never earns
  a PASSED stamp). A TARGET section shows the failure it set out to move
  (pooled talk-over p95 and the failing-fixture count, before to after) and an
  OPPOSITE-RISK section shows what a naive threshold bandaid would silently
  break (hold/backchannel fixtures and the false-yield count, before to after,
  with the new-false-yield and not-scorable guardrails flagged ok/violated), so
  a "fix" that just makes the agent yield to everything is caught. Every paired
  fixture is listed with its machine-stable compare word, and unpaired fixtures
  are reported, never dropped. The conclusion states COINCIDENCE, never
  causation ("Hotato reports coincidence, not causation."), names what the
  artifact does not prove (timing only; no controlled experiment, no cause, no
  semantic-correctness judgement), and the whole page carries no em or en
  dashes. The verdict/target/opposite-risk numbers are derived by a pure
  `verify.verdict_model(v)` and the page by `verify.render_html(v)`.
- **`hotato pr create --fixtures DIR --repo OWNER/REPO --title T [--yes]`, a
  directory of promoted fixtures turned into a pull request that adds them as
  regression tests**: reads a hotato fixtures directory (the `--out DIR` that
  `hotato fixture promote` wrote, with `scenarios/` and `audio/`) and renders a
  plain markdown PR body: a title from the caller, a line per fixture (its id,
  the `yield`/`hold` label a maintainer chose, the call it was promoted from,
  and the clip onset), and the exact `hotato run --scenarios DIR/scenarios
  --audio DIR/audio` command that scores every added fixture. The fixtures are
  described as MEASURED CANDIDATE moments saved as tests, never verdicts and
  never intent. Two boundaries are structural, not prose: the body renderer
  (`prcmd.build_pr`) is a pure, offline function -- it emits the body and the
  exact `git` and `gh` argv it *would* run and touches no network and no
  subprocess (the one filesystem read, loading the scenarios, is isolated in
  `prcmd.load_fixtures` exactly as `issuecmd` isolates its sweep read); and the
  actual side effect runs only from `pr create` AND only under `--yes` with an
  explicit `--repo`. The default is a dry run that prints the body and the exact
  commands (cut a feature branch, stage the fixture files, commit, push, `gh pr
  create`) and changes nothing. Two safety invariants hold even under `--yes`:
  the change lands on a NEW feature branch (`hotato/<title slug>` by default,
  never the default branch directly, refused if it is a protected/default branch
  or equals `--base`) and the push is never a force-push. It reuses the same
  fixture schema `hotato fixture create`/`promote` writes, so the PR that lands
  the fixtures and the command that scores them read the same files. `git` and
  `gh` are required only for `--yes`; a missing binary or a non-zero exit
  surfaces as the standard exit-2 structured error, and a failing git step never
  proceeds to `gh`.
- **`hotato issue create SWEEP_JSON --repo OWNER/REPO --top N --label L [--yes]`,
  a sweep result turned into a confirm-or-ignore GitHub issue**: renders a
  `hotato sweep --format json` (or `hotato analyze --format json`) result into a
  plain markdown issue body with a title from the run, a worst-candidate block
  (call id, time, kind, the measured overlap/gap number, the report it came
  from), and, for each of the top `--top` candidates, a confirm-or-ignore
  section carrying the exact `hotato fixture promote FILE#N` command for BOTH a
  `--expect yield` and a `--expect hold` label plus a close-it line for when the
  moment is not a turn-taking failure at all. The moments are described as
  MEASURED CANDIDATES, never verdicts and never intent. Two boundaries are
  structural, not prose: the renderer (`issuecmd.build_issue`) is a pure,
  offline function -- it emits the body and the exact `gh` argv it *would* run
  and touches no network and no subprocess; and the actual side effect runs only
  from `issue create` AND only under `--yes` with an explicit `--repo`. The
  default is a dry run that prints the body and the exact `gh issue create`
  command and creates nothing, mirroring the project default
  `github_issue_on_candidate = false`: Hotato never opens an issue on your behalf
  unless you ask for it in that exact call. The candidate parsing reuses the
  SAME parser `hotato fixture promote` uses, and the per-candidate promote
  commands and the measured-number headline reuse the SAME renderers the
  sweep/analyze dashboard draws, so a ref in the issue resolves byte-for-byte to
  the ref on the page. `gh` is required only for `--yes`; a missing binary or a
  non-zero `gh` exit surfaces as the standard exit-2 structured error.
- **`hotato init webhook --stack vapi|retell|twilio --target fastapi --out DIR`,
  a generated set-and-forget webhook worker**: scaffolds a small, self-hostable
  FastAPI worker that turns a voice platform's call-ended webhook into a passive
  turn-taking regression monitor. The worker verifies the webhook secret, then
  hands the payload to `hotato ingest` (the same composable primitive) which
  fetches the dual-channel recording READ-ONLY and scans it for CANDIDATE
  moments; it adds no vendor call of its own. It writes a candidate report and,
  when configured, posts a Slack summary and/or a GitHub notification (both off
  by default; it opens no GitHub issue unless you explicitly set
  `HOTATO_GITHUB_CREATE_ISSUES=1` with a repo and token). The scaffold emits
  eight files -- `README.md`, `hotato.yaml`, `app.py`, `requirements.txt`,
  `Dockerfile`, `.env.example`, `.github/workflows/deploy.yml`, and
  `tests/test_webhook_contract.py`. The contract test ships inside the generated
  project and pins the FOUR honesty invariants with an AST scan of `app.py`
  (never a substring match on prose): (1) it never calls a platform
  config-mutation endpoint -- all vendor I/O is delegated to `hotato ingest`, so
  the worker holds no vendor API host; (2) it never labels intent or emits a
  verdict -- the only `hotato` subcommand it may call is `ingest`, never `run`,
  `verify`, `fixture`, `--expect`, ...; (3) it verifies the webhook secret
  before any parse, fetch, or scan (constant-time `hmac.compare_digest`, 401 on
  mismatch, run first in the handler); (4) the recording fetch is read-only.
  Per-stack signature verification and event detection ship as verified template
  fragments under `hotato/templates/webhook/` and render into the worker; only
  stacks with a verified webhook and a read-only fetch are offered. The three
  offered stacks are Vapi (shared-secret `X-Vapi-Secret`; event
  `end-of-call-report`), Retell (HMAC-SHA256 over the raw body in
  `X-Retell-Signature`; event `call_ended`, webhook-driven only since Retell has
  no list endpoint), and Twilio (HMAC-SHA1 over url + sorted params in
  `X-Twilio-Signature`; the `recordingStatusCallback` `completed` status, with
  dual-channel handled read-only by `hotato ingest`). Vapi is the reference
  worker and Retell and Twilio reuse its skeleton, differing only where the
  platform differs (verification, event name/shape, recording-fetch
  channel handling). Scaffolding is offline: no network and no credentials are
  needed to generate. Gated by `tests/test_init_webhook.py`, which asserts the
  eight files land, `app.py` parses (syntax + AST), `hotato.yaml` matches the
  worker schema, and the four invariants hold under an AST scan, for all three
  stacks, and drives each stack's worker end-to-end (a bad secret is rejected
  401 before anything runs, a non-terminal event is ignored, a call-ended event
  invokes only `hotato ingest --stack STACK`).
- **Promote actions on every analyze/sweep dashboard card**: each ranked
  candidate card now carries three actions. "Promote as yield fixture" and
  "Promote as hold fixture" copy the exact `hotato fixture promote
  REPORT_JSON#RANK --expect yield|hold --id SUGGESTED_ID --out tests/hotato`
  command to the clipboard (`navigator.clipboard`, with a hidden-textarea
  `execCommand` fallback for `file://` pages); "Ignore" hides the card on
  the page only, client side, no state, pausing its embedded player first.
  The ref number is the card's own #N rank chip; the suggested id is call id
  + kind + rank, kebab-cased to the same slug rule `fixture create --id`
  enforces; the report-json name is the producing command's DEFAULT json
  result name (`hotato-analyze.json`, `hotato-sweep-STACK.json`), never the
  --out path, so the dashboard stays byte-identical whatever the page was
  saved as, and a caption names that file and how to write it. You pick the
  label; the page never does. No animation anywhere, so reduced-motion needs
  no gating: feedback is an instant text swap. Gated by
  `tests/test_analyze_promote_buttons.py`, which parses the DOM attributes
  (never substring-matches), pins the exact copied payloads, rank refs, and
  slug ids, and runs one copied command verbatim against the json it names.
- **`hotato fixture promote CANDIDATE_REF`, the confirm step of the monitor
  loop**: promote one candidate moment from a `hotato sweep --format json` or
  `hotato analyze --format json` result straight into a permanent regression
  fixture. The ref names the result file and the candidate --
  `hotato-sweep.json#3` (the Nth candidate, 1-based in rank order, the same
  #N the report shows) or `analyze.json#call_abc123:2` (the Nth candidate
  from one call, matched by source path, file name, extension-stripped stem,
  or pulled call id). The candidate carries the recording, the onset, and the
  kind, so no `--stereo` and no `--onset` is retyped; you add the
  `--expect yield|hold` label and promote reuses the exact `fixture create`
  path: the clipped two-channel `DIR/audio/ID.example.wav` plus
  `DIR/scenarios/ID.json`, scored immediately, with a not-scorable candidate
  refused with the reason (exit 2) and partial outputs removed. The
  scenario provenance records `created_by: hotato fixture promote`, the
  candidate ref, and the candidate kind. To make refs resolvable from
  anywhere, sweep/analyze envelopes now also record `folder_path` (the
  analyzed folder's absolute path); a moved result still resolves via
  `--folder DIR`, and an unresolvable recording names every path tried.
  Gated by `tests/test_fixture_promote.py`: both ref forms, end-to-end
  promotes from a real `sweep --demo` result and a real `analyze` result, the
  1-based rank contract, resolution fallbacks, and every refusal path.
- **`hotato sweep --demo`, the zero-setup first sweep**: runs the full
  pull -> analyze sweep pipeline over the two bundled real demo calls (the
  same recordings `hotato demo` scores), with no vendor account, no
  credentials, and no network. The output is a real sweep's output: the same
  HTML dashboard (default `hotato-sweep-demo.html`) and the same
  `--format json` envelope, pull summary block included, produced by the
  identical analyze code path. `--demo` names a source of calls, so combining
  it with `--stack`, `--call-id`, `--since`, `--allow-mono`, `--dir`, or any
  credential flag is a clean exit-2 usage error that names each offending
  flag. Gated by `tests/test_sweep_demo.py`, which runs every test under a
  network guard (`urllib.request.urlopen` plus raw socket connects) and
  asserts the demo envelope's key set equals a real sweep's.

## [0.4.1] - 2026-07-08

### Fixed
- **`hotato describe` and `hotato --version` self-reported "0.3.1" in the
  0.4.0 wheel**: the 0.4.0 release bump missed the `__version__` literal in
  `src/hotato/__init__.py`, so every runtime self-report -- the `--version`
  banner, the `describe` manifest's `version` field (json and text), and
  stackbench's `provenance.hotato_version` -- carried the previous release's
  number. Scores and envelopes were unaffected; only the reported version
  string was wrong. Now gated by `tests/test_version_lockstep.py`, which
  anchors `hotato.__version__`, the `describe` manifest, and installed dist
  metadata against `pyproject.toml` (the previous describe test compared the
  manifest to `__version__` itself, which agreed even when both were wrong),
  and the release checklist enumerates every version lockstep site.

## [0.4.0] - 2026-07-08

### Fixed
- **Softer unsourced wording in `docs/WHY.md` and `README.md`**: "about one in
  five reported barge-in bugs" is now "in our observed reports, many alleged
  barge-in bugs," and "the two highest-frequency complaints" is now "two
  common complaints"; no percentage or frequency ranking is claimed. Same
  treatment for "four timing failures dominate real transcripts" in
  `docs/WHY.md`, now "show up again and again."

### Added
- **`hotato describe`, the generated capability manifest**: `hotato describe
  [--format json|text]` walks `build_parser()`'s own subparsers (including the
  nested `benchmark compare` / `fixture create`) and emits every subcommand's
  name, purpose, argument list (name, type, required, default, help), and
  documented exit codes, plus the tool version and the two schema URLs read
  straight from the shipped schema files' `$id`. One call for an agent to
  learn the whole CLI instead of scraping `--help` across ~18 subparsers;
  generated from the live parser, so it can never drift from the real flags;
  pure and deterministic. Alongside it: `hotato doctor --format json` (the
  machine envelope on stdout, `report: <path>` on stderr, mirroring `demo`),
  and a single `_EXIT_CODES` source of truth that templates a uniform "Exit
  codes:" epilog into every subparser (previously only six carried one, with
  inconsistent wording); `describe`'s manifest reads the same table, so the
  help text and the manifest cannot disagree.
- **`hotato patch` / `verify` / `loop`, the closed loop (find -> fix -> prove it
  is fixed)**: three commands that carry a fix plan the rest of the way, with the
  two irreversible decisions kept in human hands. `hotato patch <fixplan.json>`
  renders a plan's abstract `{field, from, to}` into a LITERAL, paste-ready
  artifact per platform: a JSON merge-patch body plus a ready `curl` against the
  platform's real config-update endpoint (Vapi `PATCH /assistant/{id}`, Retell
  `PATCH /update-agent/{agent_id}`), using the exact field names the plan carries
  from fixmap's verified knob catalogue; for LiveKit/Pipecat, whose config lives
  in agent source, it emits the exact constructor-kwarg source edit instead of a
  fabricated endpoint; for an unknown stack it names the knob family and asks for
  a target. For the both-axes `do_not_tune_single_threshold` plan it
  emits NO config patch and prints the vendor-neutral, numbers-free
  engagement-control pointer instead (which fires ONLY on that case, never as a
  generic upsell). HONEST: patch PRODUCES the change; it never applies it to your
  platform and makes no network call (`applies_change` is pinned false).
  `hotato verify --before <old-run> --after <new-run>` gives a battery-scale
  before/after proof after you apply the change and re-capture the failing
  fixtures: "N of M fixtures that used to fail now pass, and K of L hold fixtures
  still pass". It reuses the `hotato compare` taxonomy per fixture (`fixed`,
  `regressed`, `improved`, `worse`, `unchanged`, `still_pass`, `not_scorable`)
  and aggregate's pooled-distribution definitions for the talk-over / time-to-
  yield shift. It reports COINCIDENCE, never causation; refuses the headline
  claim under low n (`--min-n`, default 3) while still printing the per-fixture
  facts; treats an unjudgeable side as `not_scorable` and an unpaired fixture as
  reported, never silently dropped; `--fail-on-regression` exits 1 on a
  regressed/worse fixture. `hotato loop [FOLDER]` is one-command orchestration
  with memory: the first run discovers candidate moments (`analyze` -> `scan` ->
  rank) into `.hotato/loop-state.json`; once you have labeled fixtures with
  `fixture create`, the next run plans a guarded fix and points at `hotato patch`
  then `hotato verify`. It tracks state across runs and NEVER auto-labels (you
  supply every yield/hold intent) or auto-applies. New docs: `docs/FIX-LOOP.md`;
  wired into `hotato describe` and the exit-code epilogs. See also
  `docs/FIX-PLANS.md`.
- **`hotato connect` / `pull` / `sweep`, the connect-once bulk pull-and-analyze
  flow**: `hotato connect <stack>` captures a stack's credentials once, runs a
  lightweight live auth check, and stores them at `~/.hotato/connections.json`
  with file mode 0600 (directory 0700) -- local only, never sent anywhere but
  the vendor's own API, never logged. After connecting, `--stack` and the key
  are optional for `pull`/`sweep` when exactly one stack is connected (they also
  fall back to the stack's environment variable). `hotato pull [--stack X]
  [--since 7d] [--limit 50] [--out DIR] [--allow-mono]` bulk-fetches recent
  recordings by looping the existing single-call `capture` fetch over each
  platform's list endpoint into a local folder; a recording that cannot be
  fetched is a clean per-file skip with its reason, never a crash. `hotato sweep`
  runs `pull` then the same zero-config `analyze` over the pulled folder = the
  flagship "connect once, see every turn-taking problem across all your real
  calls" flow, writing one self-contained offline dashboard. Every list/fetch
  endpoint is used exactly as verified verbatim in the integration spec: Vapi
  `GET /call`, Twilio `GET .../Recordings.json`, Bland `GET /v1/calls`,
  ElevenLabs `GET /v1/convai/conversations`, Synthflow `GET /v2/calls`, Millis
  `GET /call-logs`, Cartesia `GET /agents/calls`. Where the spec marks a
  list-calls endpoint unconfirmed (Retell) or a platform capture-in-your-infra
  (LiveKit, Pipecat), no endpoint is fabricated -- Retell pulls from explicit
  `--call-id` values and the limitation is documented. Platform
  payloads are treated strictly as untrusted data (a malformed payload is a
  clean error, never an action from the payload).
- **`--allow-mono` capture/pull adapters for Bland AI, ElevenLabs Conversational
  AI, Synthflow, Millis AI, and Cartesia (Line)**: each with the exact
  spec-verified list + fetch endpoint and the mono caveat. These
  platforms produce a single combined recording with no documented per-party
  channel, so scoring is degraded and gated behind `--allow-mono` /
  `HOTATO_ALLOW_MONO=1`, labelled indicative only. `capture --stack` now accepts
  these stacks in addition to the original five.
- **`docs/CONNECT.md`** (the connect/pull/sweep recipe with per-stack
  credentials) and a comprehensive rewrite of **`docs/ADAPTER-STATUS.md`**
  from the integration spec: build-now dual-channel (Vapi, Retell, Twilio,
  LiveKit, Pipecat), mono-only `--allow-mono` (Bland, ElevenLabs, Synthflow,
  Millis, Cartesia), not integrable (Deepgram Voice Agent, PlayAI), and
  unconfirmed (Regal, Thoughtly, Sindarin, Grok, and channel-layout edge cases),
  each with the exact verified endpoint and notes.
- **`hotato analyze <folder>`, the zero-config drop-a-folder flagship**: point
  it at a folder of real dual-channel call recordings and it walks EVERY
  recording label-free with the existing whole-call scanner (`hotato scan`),
  aggregates the candidate turn-taking moments across all calls, and ranks them
  by the scanner's own salience (overlap seconds / gap seconds / echo coherence)
  so the worst moments float to the top. No scenarios, no labels, no onset, no
  flags required. It writes ONE self-contained, offline HTML dashboard reusing
  the `report.py` house style and its timeline SVG renderer: each top moment
  shows the call file, the timestamp, the candidate kind, the measured number,
  and a to-scale caller/agent timeline. For the top moments (`--audio-top`,
  default 8) the REAL audio around the moment is embedded inline as a base64 WAV
  data URI (nothing uploaded, zero external requests) with the **hear-the-bug
  player**: press play and a playhead sweeps that moment's timeline in sync with
  `audio.currentTime` (via `requestAnimationFrame`), landing on the measured
  overlap or gap; reduced-motion safe (the playhead rides `timeupdate` instead
  of the animation loop). `--format json` emits the ranked candidates plus their
  metadata for an agent to drive. Framed honestly throughout as MEASURED
  candidate timing moments you review and label with `hotato fixture create`,
  never a pass/fail, a failure count, an intent claim, or an accuracy number.
  Non-dual-channel or unreadable files are reported cleanly as skipped with
  their reason, never a crash. A bare `hotato <folder>` (a directory as the
  first argument) routes to `analyze`. Exit codes: 0 ran (candidate moments
  listed, possibly zero), 2 usage/IO error. Docs: `docs/ANALYZE.md`. Reuses
  `scan.py`, `report.py`, and the stdlib WAV reader; adds `scan.activity_tracks`
  (the exact per-frame tracks the scanner walks, for drawing the per-moment
  timelines).
- **`hotato ingest`, the composable passive on-ramp**: wire a webhook to invoke
  `hotato ingest` once and every completed call is scanned for candidate
  turn-taking moments automatically, so you never have to remember to run a CLI
  after a bad call. It composes existing primitives and adds only a per-stack
  webhook parser: it parses the platform payload for the call id / recording
  locator (`message.call.id` for Vapi, top-level `event` + `call.call_id` for
  Retell, `RecordingSid` for Twilio's form-encoded `recordingStatusCallback`,
  `egressInfo.fileResults[].location` for LiveKit egress, and a user-supplied
  `recording_path` / `recording_url` for Pipecat; field paths verified against
  live vendor docs on 2026-07-07, parsed defensively where unconfirmable), reuses
  the same per-stack fetch as `hotato capture` for the dual-channel recording,
  then runs `hotato scan` for candidates. Ingest is discovery, never a pass/fail
  and never an intent claim: exit 0 means it ran (candidates possibly zero), exit
  2 means a parse/fetch/IO error or not-scorable input. It never auto-labels,
  auto-fixtures, or auto-tunes; you promote a candidate with `hotato fixture
  create`. It is not a daemon (you own the trigger), the only network is the same
  recording fetch `capture` does, and a webhook payload is treated strictly as
  untrusted data and never executed. `--out` writes an HTML candidate report; new
  guide in `docs/INGEST.md` with the webhook-to-ingest recipe per stack.
- **CI sdist guard**: a new `sdist-guard` job in
  `.github/workflows/tests.yml`, separate from the `pytest` job, builds the
  sdist, extracts it to a clean directory, installs only that extracted tree
  into a fresh venv, and runs the full pytest suite from inside it. Fails the
  build on any collection error. This is the failure mode that shipped
  unguarded in 0.2.3 and 0.3.0: a green wheel masked a broken sdist.
- **MCP registry manifest and docs**: `server.json` at the repo root (name
  `io.github.attenlabs/hotato`, matching the `mcp-name:` marker already in
  `README.md`), pointing at the `hotato[mcp]` PyPI extra and the
  `hotato-mcp` console script. `.github/workflows/release.yml` wires a
  `publish-mcp-registry` job (`mcp-publisher publish`) for the eventual
  first publish, hard-gated (`if: false`, plus workflow_dispatch-only) until
  an operator explicitly lifts it; nothing publishes today. New
  `docs/MCP.md`: copy-paste `mcpServers` configs for Claude Desktop, Cursor,
  and Codex CLI, and the `uvx --from "hotato[mcp]" hotato-mcp` footgun
  (`uvx hotato-mcp` alone fails) called out explicitly. `mcp_server.py`'s
  tool description now states the envelope schema URL and the correct
  zero-install command. `ci/github_action.yml` now says plainly it is
  hotato's own dev CI, not a copy-paste template (that footgun pointed a
  copying agent at the wrong workflow); the real drop-in stays
  `.github/workflows/hotato.yml`. `llms.txt` is reconciled to the real
  command surface: the commands shipped in 0.3.1 that it was missing
  (`capture`, `setup`, and the rest) plus `ingest` and `describe`, which are
  unreleased until this release (they were previously mislabelled here as
  shipped in 0.3.1), and both schema URLs and the MCP one-liner; new `llms-full.txt`
  concatenates README + every `docs/*.md` + `METHODOLOGY.md` + the envelope
  schema with file-boundary headers, built deterministically by
  `scripts/build_llms_full.py`. New `CITATION.cff`.

### Changed
- **`hotato demo` (and the hosted demo report) now score two real recorded
  calls**: the packaged battery's audio was two synthetic shaped-noise
  renders; it is now two real probe calls against a voice agent running a
  provider's default interruption settings -- a missed real interruption
  (`did_yield` false, 0.25 s talk-over) and a false stop on a soft
  backchannel (yielded 0.34 s in). The battery still fails on both funnel
  axes, fires the funnel pointer, and maps to the same two fix classes; the
  audio under each timeline is the exact scored WAV, and two runs remain
  byte-identical. Provenance, plainly: the recordings were made by the
  project itself, per its own recording runbook -- operator-recorded probe
  calls against a scripted fictional-pharmacy assistant. The only human
  voice is the recording operator's own; the agent side is a synthetic TTS
  voice, so no third-party speaker is present. No real names, numbers, or
  identifiers are spoken, and the clips are released under MIT with full
  per-scenario provenance and attestation carried in the scenario metadata.
  Demo copy reworded off "intentionally bad agent" to the real-call
  framing.

### Fixed
- **Atomic writes for downloads, sweep, and every `--out`**: `capture`'s
  recording download goes through a temp file + `os.replace`, so a local
  write failure after a successful fetch can never clobber a pre-existing
  file at `--out`; `sweep`'s HTML dashboard and every CLI `--out` writer use
  the same atomic helper, so an interrupted run cannot truncate a
  previously-good artifact.
- **JSON NaN safety**: every JSON emitter (cli, capture, ingest, patch,
  inspect) goes through `safe_json_dumps` with `allow_nan=False`, so
  NaN/Infinity can never ship as RFC-8259-invalid bare tokens; a non-finite
  value surfaces as the clean exit-2 usage error, and `patch` rejects
  non-finite `from`/`to`/bounds up front.
- **Loop-state validation**: `.hotato/loop-state.json` is validated on load
  (run/stage/discovery/planning/history field types, plus the stage-specific
  keys the renderer reads), so a well-typed but incomplete or hand-edited
  state file is a clean exit-2 error, never a KeyError.
- **WAV / onset / flag validation**: a `sample_rate=0` header or a malformed
  RIFF sub-chunk is a clean exit-2 error (never a ZeroDivisionError or a raw
  stdlib traceback); identical caller/agent channels are refused everywhere
  (comparing a channel against itself produced a confident, meaningless
  verdict and could mint a bogus permanent fixture); onset validity,
  out-of-range channels, and the global scan flags are validated up front so
  a bad flag is a top-level usage error, never a per-file skip that degrades
  into a false clean "found nothing"; a truncated recording is skipped with
  a reason; and one bad file never aborts an `analyze`/`loop` batch.
  (These landed across five overnight hardening rounds, each fix with a
  regression test; the vendored `_engine` stayed untouched and golden
  envelopes byte-identical throughout.)

### Security
- **Default-deny SSRF IP-block**: every vendor-response download URL in
  `capture` and `ingest` is restricted to http(s), and the resolved host is
  refused when it is loopback, private, link-local (cloud-metadata), or
  reserved -- re-checked on every redirect target. `HOTATO_ALLOW_PRIVATE_URLS`
  is the explicit opt-out. Credential headers are stripped on cross-host
  redirects, so a Bearer/Basic secret is never carried off-domain.
- **MCP input sandbox**: the MCP server's `voice_eval_run` stereo/caller/agent
  input paths are sandboxed (`HOTATO_MCP_INPUT_DIR`, else OS temp / CWD /
  bundled fixtures), mirroring the existing `report_path` sandbox.
- **Ingest sandbox, fail-closed**: `hotato ingest`'s local `recording_path`
  handling requires `HOTATO_INGEST_DIR` and fails closed, so a forged webhook
  payload cannot point the scanner at an arbitrary local file.
- **Scenario ids as safe path segments**: scenario ids are validated (no
  separators, no `..`, not absolute) before any path join in
  `run_suite`/`stackbench`/the bundled-audio fallback, plus a realpath
  containment check under `--audio`, so a crafted scenario pack can no longer
  read (or, via `--embed-audio`, exfiltrate) an arbitrary local WAV.

## [0.3.1] - 2026-07-07

### Fixed
- **Self-consistent source distribution**: the sdist now ships the small,
  non-audio test dependencies (scenario labels, manifests, the corpus
  validator, and the deterministic builders under `corpus/` and `examples/`),
  so an extracted sdist collects and runs the full test suite instead of
  hitting collection errors. The heavy real and rendered audio stays pruned;
  suite and class audio is regenerated deterministically by
  `tests/conftest.py` (seed = sha256(id)) when absent, and the tests that
  depend on absent heavy real audio skip cleanly rather than error.
- **Honest fix-plan wording in `README.md` and `docs/WHY.md`**: reworded the
  claim that every failing event returns a fix that "names the exact setting to
  change in your stack." A `plan()` may correctly refuse to tune a single
  threshold, report insufficient coverage, or emit a checklist, so the copy now
  says a fix class is always returned and, when the failure maps cleanly to
  stack config, the setting family and direction to investigate.

### Added
- **`hotato scan` self-truncation candidate**: a new candidate kind,
  `agent_stop_no_caller`, surfaces the agent going from active to quiet with
  zero caller energy anywhere nearby, a drop nothing on the caller channel
  explains (not a barge-in, not a caller-driven handoff). Additive; existing
  candidate kinds and scoring are unchanged.
- **Response-gap percentiles and a latency SLA gate**: `hotato team` and
  `hotato export` now also report p95 (alongside the existing mean/median/p90)
  for talk-over and time-to-yield, and pool `response_gap_sec` (dead air
  before the agent speaks) into the same distribution shape. `--max-response-gap
  SECONDS` on both commands gates the pooled p95 and fails (exit 1) exactly
  when it is exceeded, the same pass/fail contract as `--max-talk-over` /
  `--max-time-to-yield`. A plain export's `envelope.json` stays byte-identical
  to before; the new numbers live only in the printed summary and the
  returned manifest.
- **Echo detector**: a deterministic cross-channel coherence signal
  (`signals.echo`: `coherence`, `lag_sec`, `echo_suspected`) on every scored
  event, flagging when the caller channel looks like a lag-shifted copy of
  the agent's own audio (leaked TTS), so a stop the agent makes because it
  heard itself is no longer indistinguishable from a clean yield. New `scan`
  candidate kind `echo_correlated_activity`; a loud WARNING in `hotato
  diagnose` and the single-run text output for every echo-suspected yield;
  opt-in `--echo-gate` on `hotato run` holds a bleed-induced yield out of the
  verdict (`scorable: false`) instead of counting it as a pass. Default run
  behavior, and every existing golden verdict, is unchanged; `--echo-gate` is
  off by default.
- **Resume/restart detector**: on events where the agent yielded, an additive
  `signals.resume` block (`resumed`, `resume_gap_sec`, `restart_suspected`)
  measures from the agent's own VAD track whether it came back after the
  yield, how fast, and whether the post-resume run is long enough to look
  like a restart-from-the-top rather than a short continuation. Whether the
  resumed words repeat the earlier ones is out of scope (a transcript
  question, not a timing one).
- **Four corpus scenario classes** under `corpus/classes/` (deterministic,
  additive, same seeded-render/`--check` contract as `corpus/suites/`):
  `mid-utterance-pause`, `backchannel-multilingual`, `noise-hold`, and
  `telephony-degraded`. Detail: `corpus/classes/README.md`.
- **"Is this even a turn-taking bug?" triage** in `docs/WHY.md` and `README.md`:
  names the failure modes commonly conflated with turn-taking bugs (STT
  hallucination, client-side audio buffering, LLM verbosity/tool-selection,
  safety false-refusal, wrong-language STT) and which tool class to reach for
  instead, alongside a plain statement of the flagship case Hotato covers
  (agent-talks-over-caller and false-stop-on-backchannel).
- **Report accessibility**: the generated HTML report carries aria-labels on
  its inline SVGs and audio elements, a `main` landmark, and measured titles,
  so the artifact is navigable by assistive tech. Visual output is unchanged.
- **Startup lazy-imports**: `importlib.resources`, the report renderer, and the
  numpy accelerator used only inside `scan` are deferred to first use, so plain
  CLI paths import less at startup. Behavior and output are unchanged.

All of the above are additive optional fields or opt-in flags: `did_yield`
and `passed` for every existing fixture are unchanged, and the vendored
`src/hotato/_engine` is untouched (verify with `python3 sync_engine.py
--check`).

## [0.3.0] - 2026-07-06

### Added
- **`hotato fixture create`**: the missing piece of the regression loop. One
  bad call moment (a recording, an `--onset`, and YOUR `--expect yield|hold`
  label) becomes a permanent fixture: `scenarios/<id>.json` in the existing
  scenario schema shape (with provenance: source file, original onset,
  `created_by`) plus a two-channel `audio/<id>.example.wav`. Clips around the
  event by default (`--pre` 2.0 s / `--post` 6.0 s) and re-bases the onset to
  the clip; `--no-clip` keeps the full recording. The created fixture is
  validated by scoring it through the suite runner immediately; a not-scorable
  input is refused with the reason (exit 2) and partial outputs are
  removed unless `--force`. Overwrite refused without `--force`. Round-trips
  through `hotato run --scenarios DIR --audio DIR` as written.
- **`hotato compare`**: the shareable before/after on one fixed moment. Scores
  both takes with the identical expectation, bounds, and reference config and
  reports the per-signal movement plus one machine-stable result word:
  `fixed`, `regressed`, `improved`, `worse`, `unchanged`, `still_pass`, or
  `not_scorable`. Marks come from real measurements only; a not-scorable side
  renders NOT SCORABLE (exit 2), never an invented verdict.
  `--before-onset` / `--after-onset` handle the moment shifting between takes;
  `--out report.html` writes the HTML report with the before take as the base
  comparison; `--fail-on-worse` exits 1 on `regressed`/`worse`.
- **`hotato scan`**: candidate extraction across a WHOLE recording, as timing
  facts only. Walks the two VAD activity tracks (windowed pass, so long files
  never load fully into memory) and surfaces `overlap_while_agent_talking`
  (with overlap length and whether/when the agent went silent),
  `agent_start_during_caller`, and `long_response_gap` candidates, sorted by
  salience with `--top` (default 20). No intent claims anywhere: the output
  header states that you decide the expected behavior and label the moment
  with `hotato fixture create`.
- **`hotato diagnose` / `hotato inspect` / `hotato plan`**: the guarded,
  read-only fix ladder (landed on main unreleased; first release here).
  Diagnose explains a finished run per failing event plus a battery-level
  decision; inspect reads and normalizes the live turn-taking config (GET or
  static parse, never executed); plan combines them into a
  `hotato.fixplan.v1` proposal: at most one bounded step on one setting,
  refusal on the threshold funnel, checklist on ambiguous evidence,
  `insufficient_coverage` without a passing opposite-risk fixture, and
  `production_apply` pinned to false.
- `hotato plan` also accepts the result JSON as a positional argument
  (`hotato plan result.json`), and every plan now carries `kind: "fix-plan"`,
  a `platform_mutation` block (`performed` always false), the measured
  `evidence`, `risks`, `next_commands` (including the `hotato compare`
  verification step), and not-scorable events as `input_issues`. New Twilio
  rule: `--stack twilio` never yields agent-config advice; the plan points at
  channel assignment and the upstream voice-agent stack.
- `docs/BAD-CALL-TO-CI.md`: the five-step loop from one bad call to a CI
  gate, with the label semantics up top and explicit use/do-not-use lists;
  runnable walkthrough in `examples/bad-call-to-ci/`.

### Changed
- Label wording, stated wherever the backchannel story is told (README,
  METHODOLOGY, WHY, and the `run`/`doctor`/`demo`/`fixture create` help):
  Hotato does not infer intent. You label the expected behavior for the
  event: yield means the agent should stop for the caller. hold means the
  agent should keep speaking through a backchannel/noise/acknowledgement.
  Hotato then measures whether the timing matched that label.
- README positioning line sharpened: Hotato turns bad voice-agent call
  moments into offline regression tests.
- Input wording unified: Hotato's main scorer requires separated caller and
  agent tracks; a single mixed mono call is not enough to attribute talk-over
  reliably.

## [0.2.3] - 2026-07-06

### Changed
- Documentation clarity pass across README, docs, and the PyPI page. Every
  turn-taking term (talk-over, barge-in, yield, backchannel, endpointing, not
  scorable) is defined in plain language at first use, and fix descriptions
  name the concrete setting to change. No code or scoring behaviour changed.

## [0.2.2] - 2026-07-06

### Fixed
- Report not-scorable rendering: the HTML and Markdown reports now render a not-scorable event with a NOT SCORABLE chip (or verdict cell) and its reason, never PASS or FAIL. The overall verdict is REGRESSION when any scorable event failed, else NOT SCORABLE when any input could not be judged, else ALL PASS. Not-scorable events are excluded from the failure clusters and from the time-to-yield and talk-over distributions, and are listed in their own "Not scorable inputs" section with id and reason (never under "Failures and fixes"). The summary counts line in both formats gains `not_scorable=N` when N > 0, mirroring the CLI text. Reports for fully-scorable inputs are byte-identical to 0.2.1.

### Changed
- License metadata modernization: `pyproject.toml` now uses the SPDX string form `license = "MIT"` with `license-files = ["LICENSE"]`, replacing the deprecated license table and the OSI license classifier. Built wheels carry `License-Expression: MIT` and builds emit no license deprecation warnings. Building from source now needs setuptools 77 or newer.
- Package docstring: the fix-pointer wording is softened. Discrimination failures are not solvable by one timing threshold; where your stack provides an interruption/backchannel classifier, use it, otherwise a learned engagement-control / addressee-detection layer is needed.

## [0.2.1] - 2026-07-06

### Fixed
- Sdist completeness: `MANIFEST.in` now ships everything the packaged tests need (corpus suites and manifest, `corpus/validate.py`, `sync_engine.py`, `scripts/pr_comment.py`, golden files, docs and assets, `SECURITY.md`, adapters, examples, ci, `.github`). Rendered suite audio is pruned from the sdist; it regenerates deterministically at test session start. `python -m pytest -q` now runs fully green inside an extracted sdist.
- Not-scorable rendering: the text output renders a not-scorable event as `[NOT SCORABLE] <id>` with its reason on the next line, never as `[FAIL]`, and the summary line gains `not_scorable=N` when any event is not scorable. Applies to `run`, `doctor`, `demo`, and `capture` text output. JSON envelopes are unchanged.
- Capture exit mapping: `hotato capture` now returns `process_exit_code(env)`, so a single capture whose every event is not scorable exits 2 (unusable input) instead of 0. When the process exit code differs from the envelope `exit_code`, the trailing text line prints `process_exit_code=N`; fully-scorable runs keep the exact `exit_code=N` line.
- Defensive Vapi recording parsing: the stereo URL chain also accepts `artifact.recording.stereoRecordingUrl` and `artifact.recording.stereo.url` (when `stereo` is an object), between the current field and the deprecated legacy fields.

### Changed
- Retell copy: the first-run guide and `capture --help` now show the real self-serve path, `hotato capture --stack retell --call-id <id>` with `RETELL_API_KEY`, replacing the stale "no self-serve stereo export yet" line.
- `SECURITY.md` states the network posture precisely: network access is used only when you explicitly run hosted-stack capture commands; core scoring, reports, exports, benchmarks, and demos run offline.
- `adapters/README.md` describes separated caller/agent channels as the required input for attributable overlap measurement, with speech activity still measured by the configured VAD thresholds and frame-inspectable via `--dump-frames`.

## [0.2.0] - 2026-07-06

### Added
- `hotato demo`: packaged intentionally bad agent battery with the visual report; `--fail` returns the real regression code.
- `python -m hotato` entry point.
- Retell capture is a real multichannel fetch (prefers the scrubbed recording); Vapi capture reads the current `artifact.recording.stereoUrl` with legacy fallbacks; Twilio capture requests dual-channel media explicitly and handles the mono case cleanly; `--allow-mono` degraded opt-in.
- Not scorable semantics: a silent caller or an agent that was not talking at onset is reported as not scorable with a plain reason, never as a normal verdict; single-recording runs exit 2.
- Report audio embedding (`--embed-audio`) with a size guard; the demo report on hotato.dev carries playable synthetic audio.
- Neural cross-check verified against the real Silero model; measured properties documented.
- `docs/ADAPTER-STATUS.md` with per-stack API basis and last-verified dates; `SECURITY.md`; `docs/WHY.md`.

### Changed
- `hotato run` default output is human-readable text; CI examples use `--format json` explicitly.
- README rebuilt demo-first with a real screenshot and the live CI badge.
- Fix-map knob text refreshed to current LiveKit `TurnHandlingOptions` and Pipecat user-turn strategy APIs.

## [0.1.0] - 2026-07-05

Initial release, published on PyPI. Offline, MIT, zero-install turn-taking eval
for voice agents. It scores one narrow thing well and is honest about the rest.

### Added

- **Core scorer**: one recording or the bundled battery, returning a single
  machine-readable envelope (`schema_version` "1"). Three objective timing signals
  measured from audio energy over aligned caller/agent channels: `did_yield`,
  `seconds_to_yield` (time to yield), `talk_over_sec`. Delegated unchanged to the
  vendored MIT `barge_scoring` engine (`src/hotato/_engine`), kept byte-identical
  to upstream by `sync_engine.py` (a CI drift gate).
- **Signal bus**: a namespaced `signals` block. `barge_in` mirrors the three
  originals byte-for-byte; `latency` adds `response_gap_sec` and
  `premature_start_sec`, pure endpointing timing on the same two VAD tracks.
- **Fix map**: every failing event carries a concrete fix. `fix_class: "config"`
  is a stack-specific knob with direction and trade-off.
  `fix_class: "engagement-control"` is a both-axes discrimination failure a single
  sensitivity dial cannot solve, pointed high-level and numbers-free at an
  engagement-control / addressee-detection layer. Plus a suite-level funnel that
  fires only when both axes fail at once.
- **CLI** (`hotato`): `run` (suite or single recording), `capture` and `setup` for
  stack adapters (Vapi, Twilio, LiveKit, Pipecat; Retell status stated honestly),
  `--format json`, non-zero exit for CI, and `--dump-frames` for per-frame,
  re-derivable evidence behind every number.
- **One-tool MCP server** (`hotato-mcp`): exposes exactly one tool,
  `voice_eval_run`, returning the identical JSON envelope, so an AI agent can run
  the eval mid-task.
- **Bundled synthetic battery**: an eight-scenario `barge-in` self-test
  (interruptions, backchannels, telephony 8 kHz, double-talk, echo bleed, rapid
  turn-taking) with exact rendered ground truth. A floor and a regression guard.
- **Honest scope, everywhere**: a `limits` block in every result and in the MCP
  schema. Reproducible timing against published thresholds, an explicit ceiling,
  energy-is-not-intent, and the best input (two-channel) stated up front. Offline
  by design.
- **JSON Schema** (`src/hotato/schema/envelope.v1.json`), `METHODOLOGY.md`,
  `CONTRIBUTING.md`, `docs/CORPUS-GOVERNANCE.md`, `llms.txt`, and a stdlib-only
  core with zero required third-party dependencies.
- **`hotato doctor`**: the 5-minute path in one command. Scores your recording
  (or the bundled self-test when none is given), writes the self-contained visual
  HTML report, and opens it in a browser (best effort; `--no-open` prints the
  path). A convenience wrapper over the existing scorer and report; nothing new
  is claimed.
- **`hotato report --format {html,md} [--base BASE.json]`**: a self-contained
  visual report (inline CSS and SVG, zero external requests, opens offline). Per
  event it draws a to-scale caller/agent timeline from the real frame data with
  the overlap shaded, onset and yield markers, measured talk-over, expected vs
  actual, and the exact `ScoreConfig` thresholds used. An analytics block
  computed from the same measurements: a time-to-yield distribution strip, a
  talk-over histogram, and failure clustering by fix class. A collapsible
  per-event frame inspector puts the full frame dump behind every timeline.
  `--base` renders per-scenario talk-over and time-to-yield deltas against a
  previous envelope. Ships print CSS, so print-to-PDF from any browser.
  `--format md` renders the same content as Markdown tables.
- **`hotato team DIR [--order mtime|name] [--html team.html] [--out agg.json]`**:
  aggregates a directory of run envelopes into one trend view. Reports runs,
  mean/median/p90 talk-over and time-to-yield pooled across all events, pass rate
  per run over time, the most common failure class, and a pass-rate trend line in
  the HTML page. Fewer than 2 runs is stated plainly, never padded into a trend.
- **`hotato export ... --out DIR`**: research-grade output. Writes `events.csv`
  (one row per event, every measured signal plus verdict), `frames.csv` (one row
  per VAD frame, the evidence behind every number), and `envelope.json`. Column
  meanings are documented in comment lines at the top of each CSV. Stdlib only,
  offline.
- **`hotato benchmark`** (`src/hotato/stackbench.py`): comparable stack runs.
  Scores your captured battery per stack and compares result files side by side
  with `hotato benchmark compare`. Measurements only; no vendor numbers, no
  leaderboard, no ranking.
- **Pytest plugin**, auto-registered on install (`pytest11` entry point): a
  `hotato_score` fixture that scores a recording or suite inside any test, and an
  opt-in `--hotato-suite` session gate that runs the battery after the tests and
  fails the session on a regression. `--hotato-suite-scenarios` and
  `--hotato-suite-audio` point the gate at your own labelled sets.
- **MCP: optional `report_path`** on the one `voice_eval_run` tool. When set, the
  server also writes the self-contained HTML report there and the returned
  envelope carries `report_path` (absolute). Additive; the envelope is otherwise
  unchanged.
- **Tiered corpus suites** (`corpus/suites/`): `silver`, `silver-defects`,
  `gold`, and `gold-defects`, 112 scenarios total, all synthetic shaped noise
  rendered deterministically from each scenario's own labelled timings (seed
  `sha256(id)`). The defect suites exist to fail: every scenario in them fails on
  its labelled axis, so `exit_code 1` there proves the scorer catches what it
  claims to catch. Built and byte-verified by `corpus/suites/build_suites.py`
  (`--check` regenerates to a temp dir and byte-compares); `manifest.json` is the
  machine-readable inventory. Run any suite via
  `hotato run --suite barge-in --scenarios DIR --audio DIR`.
- **GitHub PR check** (`.github/workflows/hotato.yml` plus
  `scripts/pr_comment.py`): scores the suite on every pull request, posts one
  sticky comment (results table, pass/fail line, regressions with deltas against
  the base branch when scorable), and fails the job on a regression. See
  `docs/CI.md`.
- **Documented distribution statistics** (`src/hotato/_stats.py`): mean, median,
  and p90 used by `report` and `team` have one stdlib implementation with the
  definition in the docstring. p90 is linear interpolation between closest ranks.
  Rates are reported as fractions, never a percentage. Empty input returns null,
  never a fabricated number.
- **New docs pages**: `docs/REPORTS.md` (doctor, report, team, export),
  `docs/PYTEST.md` (the plugin and the gate), `docs/SUITES.md` (the tiered
  corpus suites), and `docs/SUBMITTING.md` (the corpus submission walkthrough).
- **Reproducible benchmark harness** (`src/hotato/benchmark.py`, run it with
  `python3 -m hotato.benchmark`). Takes labelled dual-channel recordings and
  reports per-signal measurement error in milliseconds (onset, time-to-yield,
  response-gap) plus a `did_yield` confusion matrix against the
  should_yield / should_not_yield labels. It keeps the missed-yield and
  false-yield cells separate so neither hides behind an average. Runs on the
  bundled and example synthetic fixtures out of the box and writes a JSON and
  markdown report. It is a standalone measurement tool you point at fixtures, not
  a CLI command.
- **`docs/BENCHMARK.md`**: the methodology. What is measured, why
  milliseconds-and-a-matrix is the honest metric, how to reproduce it, and the
  bring-your-own-labelled-recordings path to real validity.
- **Corpus pipeline** (`corpus/`): the tooling for the real-recording corpus. A
  labelling schema (`corpus/label.schema.json`) that extends the scenario shape
  with provenance, consent, PII, and attestation fields. A standalone stdlib
  validator (`corpus/validate.py`) that checks a `(recording, label)` pair
  conforms (two-channel WAV, required fields, timings in range, attestation). And
  a `corpus/README.md` that defers to `docs/CORPUS-GOVERNANCE.md` for consent and
  PII. Ships one clearly-labelled synthetic example and no real audio.
- **Community scaffolding**: this changelog, GitHub issue templates (bug report
  and feature request), and a pull-request template whose checklist carries the
  project's honesty rules (no accuracy %, no fabricated numbers, energy is not
  intent, do not edit the vendored `_engine`, keep the drift gate green).

### Note

- The bundled and example fixtures remain synthetic and labelled as such. This
  release ships no fabricated recording, real-model number, benchmark result,
  leaderboard, or star count. The synthetic fixtures are a floor and a regression
  guard; real validity comes from contributed, consented, human-labelled calls.

[0.9.0]: https://github.com/attenlabs/hotato/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/attenlabs/hotato/compare/v0.7.2...v0.8.0
[0.7.2]: https://github.com/attenlabs/hotato/compare/v0.7.1...v0.7.2
[0.7.1]: https://github.com/attenlabs/hotato/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/attenlabs/hotato/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/attenlabs/hotato/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/attenlabs/hotato/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/attenlabs/hotato/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/attenlabs/hotato/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/attenlabs/hotato/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/attenlabs/hotato/compare/v0.2.3...v0.3.0
[0.2.3]: https://github.com/attenlabs/hotato/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/attenlabs/hotato/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/attenlabs/hotato/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/attenlabs/hotato/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/attenlabs/hotato/releases/tag/v0.1.0
