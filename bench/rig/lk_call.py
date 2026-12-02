#!/usr/bin/env python3
"""One bench call against LiveKit Agents' default voice agent, in process.

The agent is a stock ``AgentSession`` with Silero VAD and every turn-handling
option at the framework default (endpointing, turn detection, interruption,
preemptive generation, false-interruption resume). Only the services are set,
from the run's profile (``profiles.py``), plus the battery's agent setup (the
system prompt and the first message). No LiveKit server: the session's audio
input and output are the call rig's line (``callrig.py``), drained at real time.

    python lk_call.py --scenario-json S --out-wav OUT --callers DIR --profile local

Writes the two-channel recording to OUT and a sidecar OUT.json.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from importlib.metadata import version

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import callrig  # noqa: E402
import numpy as np  # noqa: E402
import profiles  # noqa: E402
from livekit import rtc  # noqa: E402
from livekit.agents import Agent, AgentSession  # noqa: E402
from livekit.agents.voice import io  # noqa: E402

STACK = "livekit-agents"


class RigAudioInput(io.AudioInput):
    def __init__(self, rig: callrig.CallRig) -> None:
        super().__init__(label="bench-rig")
        self._rig = rig

    async def __anext__(self) -> rtc.AudioFrame:
        pcm = await self._rig.inbox.get()
        return rtc.AudioFrame(pcm.tobytes(), callrig.SAMPLE_RATE, 1, pcm.size)


class _Segment:
    __slots__ = ("pushed", "start_total", "done")

    def __init__(self) -> None:
        self.pushed = 0
        self.start_total = None
        self.done = False


class RigAudioOutput(io.AudioOutput):
    """The agent's speaker: frames go to the rig's line, which plays them in real time."""

    def __init__(self, rig: callrig.CallRig) -> None:
        super().__init__(label="bench-rig", capabilities=io.AudioOutputCapabilities(pause=True),
                         sample_rate=callrig.SAMPLE_RATE)
        self._rig = rig
        self._cur = None
        self._open = []  # segments captured and not yet finished

    async def capture_frame(self, frame: rtc.AudioFrame) -> None:
        await super().capture_frame(frame)
        if self._cur is None:
            seg = _Segment()
            self._cur = seg
            self._open.append(seg)
            self._rig.playout.mark(lambda s=seg: self._started(s))
        pcm = np.frombuffer(frame.data, dtype=np.int16)
        self._cur.pushed += pcm.size
        self._rig.playout.push(pcm)

    def _started(self, seg: _Segment) -> None:
        if seg.done or seg.start_total is not None:
            return
        seg.start_total = self._rig.playout.played_total
        self.on_playback_started(created_at=time.time())

    def _finished(self, seg: _Segment, interrupted: bool) -> None:
        if seg.done:
            return
        seg.done = True
        played = 0
        if seg.start_total is not None:
            played = min(seg.pushed, self._rig.playout.played_total - seg.start_total)
        if not interrupted:
            played = seg.pushed
        if seg in self._open:
            self._open.remove(seg)
        self.on_playback_finished(playback_position=played / callrig.SAMPLE_RATE,
                                  interrupted=interrupted)

    def flush(self) -> None:
        super().flush()
        seg, self._cur = self._cur, None
        if seg is not None:
            self._rig.playout.mark(lambda s=seg: self._finished(s, False))

    def clear_buffer(self) -> None:
        self._rig.playout.clear()
        self._rig.playout.paused = False
        self._cur = None
        for seg in list(self._open):
            self._finished(seg, True)

    def pause(self) -> None:
        super().pause()
        self._rig.playout.paused = True

    def resume(self) -> None:
        super().resume()
        self._rig.playout.paused = False


def build_session(profile: str) -> AgentSession:
    from livekit.plugins import openai, silero

    p = profiles.describe(profile)
    if profile == "local":
        stt = openai.STT(base_url=p["stt"]["base_url"], api_key="local", model="whisper-1",
                         language="en", use_realtime=False)
        tts = openai.TTS(base_url=p["tts"]["base_url"], api_key="local", model="tts-1",
                         voice="alloy", response_format="pcm")
    else:
        from livekit.plugins import google

        stt = google.STT(model=p["stt"]["model"], location=p["stt"]["location"],
                         languages=p["stt"]["language"], detect_language=False)
        tts = google.TTS(voice_name=p["tts"]["voice"], language=p["tts"]["language"])
    llm = openai.LLM(base_url=p["llm"]["base_url"], api_key=profiles.llm_api_key(profile),
                     model=p["llm"]["model"])
    return AgentSession(stt=stt, llm=llm, tts=tts, vad=silero.VAD.load())


def stack_info() -> dict:
    pkgs = {}
    for name in ("livekit-agents", "livekit", "livekit-plugins-silero", "livekit-plugins-openai",
                 "livekit-plugins-google"):
        try:
            pkgs[name] = version(name)
        except Exception:  # noqa: BLE001 - a missing optional plugin is recorded as absent
            pkgs[name] = None
    return {"stack": STACK, "version": pkgs["livekit-agents"], "packages": pkgs,
            "agent": "AgentSession(stt, llm, tts, vad=silero.VAD.load()); every turn_handling option at its default"}


async def run(args) -> dict:
    with open(args.scenario_json, encoding="utf-8") as fh:
        scenario = json.load(fh)
    setup = scenario["agent_setup"]
    rig = callrig.CallRig(scenario, args.callers)
    # From here on a failure is the stack's: the call still runs (a silent agent)
    # and is recorded, so it scores as the stack's failure, not a capture failure.
    stack_error = None
    session = None
    try:
        session = build_session(args.profile)
        session.input.audio = RigAudioInput(rig)
        session.output.audio = RigAudioOutput(rig)

        @session.on("agent_state_changed")
        def _agent_state(ev):
            rig.note("agent_state", state=str(ev.new_state))

        @session.on("user_state_changed")
        def _user_state(ev):
            rig.note("user_state", state=str(ev.new_state))

        @session.on("user_input_transcribed")
        def _transcribed(ev):
            if ev.is_final:
                rig.note("user_transcript", text=ev.transcript[:200])

        await session.start(Agent(instructions=setup["system_prompt"]))
    except Exception as exc:  # noqa: BLE001 - recorded as the stack's failure
        stack_error = f"{type(exc).__name__}: {exc}"[:300]
    call = asyncio.create_task(rig.run())
    if stack_error is None:
        await asyncio.sleep(0.5)
        try:
            session.say(setup["first_message"])
        except Exception as exc:  # noqa: BLE001
            stack_error = f"{type(exc).__name__}: {exc}"[:300]
    await call
    meta = rig.write(args.out_wav)
    if stack_error:
        meta["stack_error"] = stack_error
    try:
        if session is not None:
            await asyncio.wait_for(session.aclose(), timeout=10)
    except Exception as exc:  # noqa: BLE001 - the call is recorded; a slow close is noted only
        meta["close_error"] = type(exc).__name__
    meta.update(stack_info())
    meta["profile"] = profiles.describe(args.profile)
    meta["scenario"] = scenario["id"]
    return meta


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scenario-json", required=True)
    ap.add_argument("--out-wav", required=True)
    ap.add_argument("--callers", required=True)
    ap.add_argument("--profile", choices=profiles.PROFILES, default="local")
    args = ap.parse_args(argv)
    meta = asyncio.run(run(args))
    with open(args.out_wav + ".json", "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2, sort_keys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
