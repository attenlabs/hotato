"""A minimal Pipecat bot. hotato's recorder writes each session as a
two-channel WAV (caller channel 0, bot channel 1) under recordings/, where
tests/test_hotato_turn_taking.py checks it."""

from pipecat.pipeline.pipeline import Pipeline

from hotato.integrations.pipecat import recorder


def build_pipeline(transport, stt, llm, tts, context_aggregator) -> Pipeline:
    return Pipeline([
        transport.input(),
        stt,
        context_aggregator.user(),
        llm,
        tts,
        transport.output(),
        recorder("recordings/session.wav"),
        context_aggregator.assistant(),
    ])
