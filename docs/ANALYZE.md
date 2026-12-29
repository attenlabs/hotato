# Folder dashboards

`hotato check FOLDER --out PATH` writes the **scan** dashboard without audio.
See [Reports](REPORTS.md) for file and directory rules. It does not export
ranked candidates, embed clips or write a sibling JSON file.

## Legacy `hotato analyze`: drop a folder, hear the bug

Point it at a folder of dual-channel call recordings and it finds the
worst turn-taking moments across all of them, ranks them, and lets you
hear each one.

```bash
hotato analyze ./recordings --out hotato-analyze.html
```

Writes an offline HTML dashboard and the ranked candidates beside it
(`hotato-analyze.json`, with a content suffix if necessary to protect an
existing report). Pin buttons use that file and the displayed rank. Run the
copied command in the report directory. Only a barge-in or talk-over with
confirmed channel roles can be pinned, never a gap or suspected echo.

## What it does

For every `.wav` under the folder (walked recursively, sorted), `analyze`:

1. runs the same whole-call scanner as [`hotato scan`](../src/hotato/scan.py):
   walks caller/agent activity across the call, label-free, and emits
   candidate timing moments (`overlap_while_agent_talking`,
   `agent_start_during_caller`, `long_response_gap`,
   `agent_stop_no_caller`, `echo_correlated_activity`), each with a
   timestamp and a measured number;
2. aggregates the candidates across every call and ranks them by salience
   (overlap seconds / gap seconds / echo coherence), so the worst moments
   float to the top.

Then it emits three things.

### 1. A ranked dashboard

One card per top moment, in the [report](REPORTS.md) house
style: the call file, timestamp, candidate kind, measured number, and a
to-scale caller/agent timeline (activity spans, the talk-over band, the
onset marker, and a yield marker where the agent went silent).

### 2. The hear-the-bug player

For the top `--audio-top` moments (default 8), audio around the moment
embeds inline as base64 WAV, so the page stays self-contained. Press play
and a **playhead** sweeps the timeline in lockstep: you hear the
talk-over or dead-air land exactly where the chart marks it. It tracks
playback under `prefers-reduced-motion` too.

Only the top moments carry audio; the rest show the timeline. That, plus
`--pre`/`--post` and a total audio budget, keeps the page a manageable
size.

### 3. JSON for agents

```bash
hotato analyze ./recordings --format json
```

Prints the ranked candidates and their metadata (source file, timestamp,
kind, salience, measured durations, audio/timeline window) to stdout,
capped by `--top`. `--out FILE` writes the same JSON. Use `--top 0` for all candidates.

## Framing

Each result is a **measured candidate timing moment**: a timestamp and a
number, not a verdict on intent. Energy sounds the same whether a caller
said "mhm" or "stop," so you decide and label the moments that matter:

```bash
hotato pin --stereo call.wav --onset 2.4 \
    --expect yield --id found-moment-001 --out tests/hotato
```

Substitute your recording and onset. Use `--expect hold` for a backchannel.

Non-dual-channel or unreadable files land in a "Skipped files" section
with their reason (a mono mix can't attribute talk-over), and the run
continues. A subfolder that cannot be read stops the run and is named (exit 2);
only folders that a system keeps for itself on a drive, such as `lost+found` or its
trash, are passed over. A linked subfolder (symlink) is not followed; a note says so.

## Flags

| flag | default | meaning |
| --- | --- | --- |
| `FOLDER` | (required) | directory of dual-channel WAVs, walked recursively |
| `--top` | 25 | ranked moments shown in the dashboard / stdout JSON (0 = all) |
| `--audio-top` | 8 | top moments that get the embedded hear-the-bug player |
| `--pre` | 2.0 | seconds of audio/timeline kept before each moment |
| `--post` | 4.0 | seconds of audio/timeline kept after each moment |
| `--min-gap` | 2.0 | minimum response gap (seconds) to surface as a candidate |
| `--caller-channel` / `--agent-channel` | 0 / 1 | channel assignment |
| `--format` | `html` | `html` (dashboard) or `json` (ranked candidates) |
| `--out` | `hotato-analyze.html` for HTML; stdout only for JSON | where to write the dashboard or a copy of the JSON |
| `--no-open` | off | do not launch a browser for the dashboard |

## Exit codes

- **0**: ran -- candidate moments listed across the folder, possibly zero.
- **2**: usage error (the path is not a folder) or an IO error reading it.

Everything, audio included, stays on your machine.
