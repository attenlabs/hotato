#!/usr/bin/env python3
"""One bench call against Pipecat's default voice bot, in process.

The bot is Pipecat's quickstart pipeline -- transport in, STT, user context
aggregator (Silero VAD), LLM, TTS, transport out, assistant aggregator -- with
every turn setting at the framework default (the default user-turn strategies:
VAD and transcription to start a turn, the local Smart Turn model to end it;
interruptions on). Only the services are set, from the run's profile
(``profiles.py``), plus the battery's agent setup. The transport is the call
rig's line (``callrig.py``): its output blocks like a sound card does, so the
bot's own media sender paces and interrupts its audio as it would on a call.

    python pc_call.py --scenario-json S --out-wav OUT --callers DIR --profile local

Writes the two-channel recording to OUT and a sidecar OUT.json.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from importlib.metadata import version

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import callrig  # noqa: E402
import numpy as np  # noqa: E402
import profiles  # noqa: E402
from pipecat.audio.vad.silero import SileroVADAnalyzer  # noqa: E402
from pipecat.frames.frames import (  # noqa: E402
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    StartFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed  # noqa: E402
from pipecat.pipeline.pipeline import Pipeline  # noqa: E402
from pipecat.pipeline.runner import PipelineRunner  # noqa: E402
from pipecat.pipeline.worker import PipelineParams, PipelineWorker  # noqa: E402
from pipecat.processors.aggregators.llm_context import LLMContext  # noqa: E402
from pipecat.processors.aggregators.llm_response_universal import (  # noqa: E402
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.transports.base_input import BaseInputTransport  # noqa: E402
from pipecat.transports.base_output import BaseOutputTransport  # noqa: E402
from pipecat.transports.base_transport import BaseTransport, TransportParams  # noqa: E402

STACK = "pipecat"
# The line accepts at most this much queued audio before a write blocks: a sound
# card's buffer, about two 20 ms frames.
LINE_BUFFER_SAMPLES = 2 * callrig.FRAME


class RigInput(BaseInputTransport):
    def __init__(self, rig: callrig.CallRig, params: TransportParams) -> None:
        super().__init__(params)
        self._rig = rig
        self._pump_task = None

    async def start(self, frame: StartFrame):
        await super().start(frame)
        await self.set_transport_ready(frame)
        if self._pump_task is None:
            self._pump_task = self.create_task(self._pump())

    async def _pump(self):
        while True:
            pcm = await self._rig.inbox.get()
            await self.push_audio_frame(InputAudioRawFrame(
                audio=pcm.tobytes(), sample_rate=callrig.SAMPLE_RATE, num_channels=1))

    async def _stop_pump(self):
        if self._pump_task is not None:
            await self.cancel_task(self._pump_task)
            self._pump_task = None

    async def stop(self, frame):
        await self._stop_pump()
        await super().stop(frame)

    async def cancel(self, frame):
        await self._stop_pump()
        await super().cancel(frame)


class RigOutput(BaseOutputTransport):
    def __init__(self, rig: callrig.CallRig, params: TransportParams, ready: asyncio.Event) -> None:
        super().__init__(params)
        self._rig = rig
        self._ready = ready

    async def start(self, frame: StartFrame):
        await super().start(frame)
        await self.set_transport_ready(frame)
        self._ready.set()

    async def write_audio_frame(self, frame: OutputAudioRawFrame) -> bool:
        self._rig.playout.push(np.frombuffer(frame.audio, dtype=np.int16))
        while self._rig.playout.buffered_samples > LINE_BUFFER_SAMPLES:
            await asyncio.sleep(0.005)
        return True


class RigTransport(BaseTransport):
    def __init__(self, rig: callrig.CallRig, params: TransportParams) -> None:
        super().__init__()
        self.ready = asyncio.Event()
        self._in = RigInput(rig, params)
        self._out = RigOutput(rig, params, self.ready)

    def input(self):
        return self._in

    def output(self):
        return self._out


class Notes(BaseObserver):
    """Stack events on the call clock, for the sidecar (diagnostics only)."""

    def __init__(self, rig: callrig.CallRig) -> None:
        super().__init__()
        self._rig = rig
        self._seen = set()

    async def on_push_frame(self, data: FramePushed):
        f = data.frame
        if f.id in self._seen:
            return
        kinds = {BotStartedSpeakingFrame: "bot_started", BotStoppedSpeakingFrame: "bot_stopped",
                 UserStartedSpeakingFrame: "user_started", UserStoppedSpeakingFrame: "user_stopped",
                 InterruptionFrame: "interruption"}
        for cls, kind in kinds.items():
            if isinstance(f, cls):
                self._seen.add(f.id)
                self._rig.note(kind)
                return
        if isinstance(f, TranscriptionFrame):
            self._seen.add(f.id)
            self._rig.note("user_transcript", text=(f.text or "")[:200])


def build_services(profile: str, system_prompt: str):
    from pipecat.services.openai.llm import OpenAILLMService

    p = profiles.describe(profile)
    if profile == "local":
        from pipecat.services.openai.stt import OpenAISTTService
        from pipecat.services.openai.tts import OpenAITTSService

        stt = OpenAISTTService(base_url=p["stt"]["base_url"], api_key="local",
                               settings=OpenAISTTService.Settings(model="whisper-1"))
        # OpenAI-format speech is 24 kHz; the output transport resamples it to the line
        tts = OpenAITTSService(base_url=p["tts"]["base_url"], api_key="local", sample_rate=24000,
                               settings=OpenAITTSService.Settings(model="tts-1", voice="alloy"))
    else:
        from pipecat.services.google.stt import GoogleSTTService
        from pipecat.services.google.tts import GoogleTTSService

        stt = GoogleSTTService(location=p["stt"]["location"],
                               settings=GoogleSTTService.Settings(model=p["stt"]["model"]))
        tts = GoogleTTSService(voice_id=p["tts"]["voice"])
    llm = OpenAILLMService(base_url=p["llm"]["base_url"], api_key=profiles.llm_api_key(profile),
                           settings=OpenAILLMService.Settings(model=p["llm"]["model"],
                                                              system_instruction=system_prompt))
    return stt, llm, tts


def stack_info() -> dict:
    return {"stack": STACK, "version": version("pipecat-ai"),
            "packages": {"pipecat-ai": version("pipecat-ai")},
            "agent": ("Pipeline(input, stt, user aggregator (SileroVADAnalyzer), llm, tts, output, "
                      "assistant aggregator); default user-turn strategies; PipelineParams defaults")}


async def run(args) -> dict:
    with open(args.scenario_json, encoding="utf-8") as fh:
        scenario = json.load(fh)
    setup = scenario["agent_setup"]
    rig = callrig.CallRig(scenario, args.callers)
    # From here on a failure is the stack's: the call still runs (a silent agent)
    # and is recorded, so it scores as the stack's failure, not a capture failure.
    stack_error = None
    worker = run_task = None
    try:
        params = TransportParams(audio_in_enabled=True, audio_out_enabled=True,
                                 audio_in_sample_rate=callrig.SAMPLE_RATE,
                                 audio_out_sample_rate=callrig.SAMPLE_RATE)
        transport = RigTransport(rig, params)
        stt, llm, tts = build_services(args.profile, setup["system_prompt"])
        context = LLMContext()
        user_agg, assistant_agg = LLMContextAggregatorPair(
            context, user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer()))
        pipeline = Pipeline([transport.input(), stt, user_agg, llm, tts, transport.output(),
                             assistant_agg])
        worker = PipelineWorker(pipeline, params=PipelineParams(
            audio_in_sample_rate=callrig.SAMPLE_RATE, audio_out_sample_rate=callrig.SAMPLE_RATE),
            observers=[Notes(rig)])
        runner = PipelineRunner(handle_sigint=False)
        run_task = asyncio.create_task(runner.run(worker))
        await asyncio.wait_for(transport.ready.wait(), timeout=60)
    except Exception as exc:  # noqa: BLE001 - recorded as the stack's failure
        stack_error = f"{type(exc).__name__}: {exc}"[:300]
    call = asyncio.create_task(rig.run())
    if stack_error is None:
        await asyncio.sleep(0.5)
        try:
            await worker.queue_frame(TTSSpeakFrame(setup["first_message"]))
        except Exception as exc:  # noqa: BLE001
            stack_error = f"{type(exc).__name__}: {exc}"[:300]
    await call
    meta = rig.write(args.out_wav)
    if stack_error:
        meta["stack_error"] = stack_error
    try:
        if worker is not None:
            await asyncio.wait_for(worker.cancel(), timeout=10)
        if run_task is not None:
            await asyncio.wait_for(run_task, timeout=10)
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
