"""The call rig: one real-time, in-process call between the scripted caller and a stack.

A stack adapter (``lk_call.py``, ``pc_call.py``) wires the stack's own agent to
two objects of this module and nothing else:

* :attr:`CallRig.inbox` -- an ``asyncio.Queue`` of 20 ms caller frames
  (16 kHz mono int16 numpy arrays): what the agent hears;
* :attr:`CallRig.playout` -- a :class:`Playout` buffer the agent's audio output
  writes into. The rig plays it out at real time, 20 ms per tick, the way a
  phone line or a WebRTC track drains a jitter buffer. A cleared buffer stops at
  once; a paused one plays silence.

Each tick the rig sends one caller frame and plays one agent frame, and both go
into a two-channel recording (caller channel 0, agent channel 1). The recording
is what hotato's scorer measures, exactly as it would measure a real call.

The caller runs the battery scenario's program: each scripted turn starts a set
delay after an anchor heard on the line --

* ``agent_onset``: the agent's audio becomes audible (2 frames over the level);
* ``agent_end``: the agent's audio has been silent ``END_CONFIRM_SEC`` and
  nothing is queued to play; the anchor time is when the audio stopped;
* ``caller_end``: the caller's previous turn ended.

The program, the delays and the give-up rule are the battery's
(:mod:`hotato.leaderboard.battery`); the audio of each turn is the published
caller set. Stdlib + numpy only, so it runs inside any stack's environment.
"""
from __future__ import annotations

import asyncio
import collections
import json
import os
import time
import wave
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

import numpy as np

SAMPLE_RATE = 16000
FRAME = 320  # 20 ms at 16 kHz
FRAME_SEC = FRAME / SAMPLE_RATE
AUDIBLE_RMS = 200.0  # int16 RMS (about -44 dBFS): the agent is audible on the line
ONSET_FRAMES = 2
END_CONFIRM_SEC = 0.4
MAX_CALL_SEC = 90.0


class Playout:
    """The agent side of the line: audio queued for playback, drained 20 ms per tick.

    ``push`` queues int16 samples; ``mark`` queues a callback that fires when
    playback reaches that point; ``clear`` drops everything queued (markers
    included) and returns how many samples it dropped."""

    def __init__(self) -> None:
        self._q: Deque[Any] = collections.deque()
        self._samples = 0
        self.paused = False
        self.played_total = 0

    @property
    def buffered_samples(self) -> int:
        return self._samples

    def push(self, pcm: np.ndarray) -> None:
        pcm = np.asarray(pcm, dtype=np.int16).reshape(-1)
        if pcm.size:
            self._q.append(pcm)
            self._samples += pcm.size

    def mark(self, callback: Callable[[], None]) -> None:
        self._q.append(callback)

    def clear(self) -> int:
        dropped = self._samples
        self._q.clear()
        self._samples = 0
        return dropped

    def take(self) -> Tuple[np.ndarray, List[Callable[[], None]]]:
        """The next 20 ms of line audio and the markers it passed."""
        out = np.zeros(FRAME, dtype=np.int16)
        fired: List[Callable[[], None]] = []
        while self._q and callable(self._q[0]):
            fired.append(self._q.popleft())
        if self.paused:
            return out, fired
        filled = 0
        while filled < FRAME and self._q:
            head = self._q[0]
            if callable(head):
                fired.append(self._q.popleft())
                continue
            n = min(FRAME - filled, head.size)
            out[filled:filled + n] = head[:n]
            filled += n
            if n == head.size:
                self._q.popleft()
            else:
                self._q[0] = head[n:]
        self._samples -= filled
        self.played_total += filled
        while self._q and callable(self._q[0]):
            fired.append(self._q.popleft())
        return out, fired


def read_wav_mono16k(path: str) -> np.ndarray:
    with wave.open(path, "rb") as w:
        if w.getframerate() != SAMPLE_RATE or w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError(f"{os.path.basename(path)}: caller audio must be 16 kHz mono int16")
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).copy()


def load_caller_turns(scenario: Dict[str, Any], callers_dir: str) -> List[np.ndarray]:
    """The caller-set audio for each scripted turn, checked against the manifest."""
    import hashlib

    with open(os.path.join(callers_dir, "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    sid = scenario["id"]
    script = scenario["scenario"]["caller"]["script"]
    out = []
    for i, step in enumerate(script):
        entry = next((t for t in manifest["turns"] if t["scenario"] == sid and t["turn"] == i), None)
        if entry is None or entry["text"] != step["say"]:
            raise ValueError(f"caller set has no matching audio for {sid} turn {i}")
        path = os.path.join(callers_dir, entry["file"])
        with open(path, "rb") as fh:
            if hashlib.sha256(fh.read()).hexdigest() != entry["sha256"]:
                raise ValueError(f"caller audio {entry['file']} does not match its manifest sha256")
        out.append(read_wav_mono16k(path))
    return out


class CallerProgram:
    """The battery's caller program, driven by what is heard on the line."""

    def __init__(self, scenario: Dict[str, Any], turns_audio: List[np.ndarray]) -> None:
        self.program = scenario["program"]
        self.audio = turns_audio
        self.tail = float(scenario["tail_sec"])
        self.max_wait = float(scenario["constants"]["max_anchor_wait_sec"])
        self.step = 0
        self.cur: Optional[Tuple[int, int]] = None  # (turn, sample position)
        self.next_start: Optional[float] = None
        self.last_caller_end = 0.0
        self.end_time: Optional[float] = None
        self.gave_up = False
        self.turns: List[Dict[str, Any]] = []

    def next_frame(self, t: float, onsets: List[float], ends: List[float]) -> np.ndarray:
        """Caller audio for the tick starting at ``t``."""
        if self.cur is None and self.step < len(self.program) and self.next_start is None:
            step = self.program[self.step]
            anchor, delay = step["anchor"], float(step["delay_sec"])
            if anchor == "caller_end":
                self.next_start = self.last_caller_end + delay
            else:
                pool = onsets if anchor == "agent_onset" else ends
                hit = next((x for x in pool if x >= self.last_caller_end - 1e-9), None)
                if hit is not None:
                    self.next_start = hit + delay
                elif t - self.last_caller_end > self.max_wait:
                    self.gave_up = True
                    self.step = len(self.program)
        if self.cur is None and self.next_start is not None and t >= self.next_start - 1e-9:
            turn = self.program[self.step]["turn"]
            self.cur = (turn, 0)
            self.turns.append({"turn": turn, "start_sec": round(t, 3),
                               "anchor": self.program[self.step]["anchor"],
                               "planned_sec": round(self.next_start, 3)})
        frame = np.zeros(FRAME, dtype=np.int16)
        if self.cur is not None:
            turn, pos = self.cur
            chunk = self.audio[turn][pos:pos + FRAME]
            frame[:chunk.size] = chunk
            pos += FRAME
            if pos >= self.audio[turn].size:
                end = t + chunk.size / SAMPLE_RATE
                self.turns[-1]["end_sec"] = round(end, 3)
                self.last_caller_end = end
                self.cur = None
                self.next_start = None
                self.step += 1
            else:
                self.cur = (turn, pos)
        if self.step >= len(self.program) and self.cur is None and self.end_time is None:
            self.end_time = max(self.last_caller_end, t) + self.tail
        return frame

    def done(self, t: float) -> bool:
        return self.end_time is not None and t >= self.end_time


class LineListener:
    """Agent onsets and ends as heard on the line (the played-out agent audio)."""

    def __init__(self) -> None:
        self.onsets: List[float] = []
        self.ends: List[float] = []
        self._run = 0
        self._speaking = False
        self._last_audible_end = 0.0

    def feed(self, t: float, frame: np.ndarray, buffered: int) -> None:
        audible = float(np.sqrt(np.mean(frame.astype(np.float64) ** 2))) >= AUDIBLE_RMS
        if audible:
            self._run += 1
            self._last_audible_end = t + FRAME_SEC
            if not self._speaking and self._run >= ONSET_FRAMES:
                self._speaking = True
                self.onsets.append(round(t - (ONSET_FRAMES - 1) * FRAME_SEC, 3))
        else:
            self._run = 0
            if (self._speaking and buffered == 0
                    and t + FRAME_SEC - self._last_audible_end >= END_CONFIRM_SEC - 1e-9):
                self._speaking = False
                self.ends.append(round(self._last_audible_end, 3))


class CallRig:
    """Runs one call in real time and records it."""

    def __init__(self, scenario: Dict[str, Any], callers_dir: str) -> None:
        self.scenario = scenario
        self.program = CallerProgram(scenario, load_caller_turns(scenario, callers_dir))
        self.inbox: "asyncio.Queue[np.ndarray]" = asyncio.Queue()
        self.playout = Playout()
        self.listener = LineListener()
        self.caller_track: List[np.ndarray] = []
        self.agent_track: List[np.ndarray] = []
        self.started_at: Optional[float] = None
        self.max_lag_sec = 0.0
        self.events: List[Dict[str, Any]] = []

    def note(self, kind: str, **fields: Any) -> None:
        """Adapters log stack events (state changes, transcripts) on the call clock."""
        t = 0.0 if self.started_at is None else time.monotonic() - self.started_at
        self.events.append(dict(fields, kind=kind, t=round(t, 3)))

    async def run(self, max_sec: float = MAX_CALL_SEC) -> None:
        loop = asyncio.get_running_loop()
        self.started_at = time.monotonic()
        start = loop.time()
        tick = 0
        while True:
            t = tick * FRAME_SEC
            if self.program.done(t) or t >= max_sec:
                break
            caller = self.program.next_frame(t, self.listener.onsets, self.listener.ends)
            self.inbox.put_nowait(caller)
            agent, fired = self.playout.take()
            for cb in fired:
                cb()
            self.listener.feed(t, agent, self.playout.buffered_samples)
            self.caller_track.append(caller)
            self.agent_track.append(agent)
            tick += 1
            delay = start + tick * FRAME_SEC - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            else:
                self.max_lag_sec = max(self.max_lag_sec, -delay)
                await asyncio.sleep(0)

    def write(self, out_wav: str) -> Dict[str, Any]:
        caller = np.concatenate(self.caller_track) if self.caller_track else np.zeros(0, np.int16)
        agent = np.concatenate(self.agent_track) if self.agent_track else np.zeros(0, np.int16)
        stereo = np.empty(caller.size * 2, dtype=np.int16)
        stereo[0::2] = caller
        stereo[1::2] = agent
        with wave.open(out_wav, "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            w.writeframes(stereo.tobytes())
        return {
            "duration_sec": round(caller.size / SAMPLE_RATE, 3),
            "caller_turns": self.program.turns,
            "caller_gave_up": self.program.gave_up,
            "agent_onsets_sec": self.listener.onsets,
            "agent_ends_sec": self.listener.ends,
            "max_tick_lag_sec": round(self.max_lag_sec, 4),
            "events": self.events,
        }
