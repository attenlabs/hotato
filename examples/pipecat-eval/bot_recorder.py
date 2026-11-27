"""The bot-side route: record a live Pipecat pipeline as two channels.

Use this when the eval runs in another process (`pipecat eval suite` spawns
one per scenario) or when you test the bot without Pipecat Evals. Add ONE
processor after transport.output(); the WAV is written when the pipeline
ends (EndFrame / CancelFrame), user on channel 0, bot on channel 1.

    from hotato.integrations.pipecat import recorder

    rec = recorder("hotato-output/session.wav")            # <- the added line
    pipeline = Pipeline([
        transport.input(), stt, context_aggregator.user(), llm, tts,
        transport.output(), rec,
        context_aggregator.assistant(),
    ])

Then, in a test or after the run:

    from hotato.turn_checks import check_recording
    check_recording("hotato-output/session.wav", max_dead_air_sec=4.0).assert_ok()

or from a shell:  hotato autopsy hotato-output/session.wav

The recording reads a session that ran at real time (a transport). Frames
pushed by pipecat.tests.utils.run_test arrive faster than real time, so their
timeline is not a call's.
"""
