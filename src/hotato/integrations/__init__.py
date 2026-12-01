"""Optional framework integrations for hotato.

Each submodule imports its framework lazily, only when you call into it, so
``import hotato`` stays dependency-free and these modules import cleanly with
no framework installed:

  hotato.integrations.pipecat   capture a Pipecat Evals session (or a Pipecat
                                bot pipeline) as a two-channel recording and
                                assert the turn-taking checks.  ``hotato[pipecat]``
  hotato.integrations.livekit   read a LiveKit AgentSession's two-channel
                                recording and assert the same checks.
                                ``hotato[livekit]``
  hotato.integrations.livekit_reporter
                                attach to an AgentSession in a LiveKit job;
                                scores the session's recording at shutdown and
                                writes the report plus an event log.
  hotato.integrations.pipecat_observer
                                a Pipecat pipeline observer that records both
                                sides and scores the session when it ends.
  hotato.integrations.otel      export hotato findings as OpenTelemetry spans
                                over OTLP (Langfuse, Arize Phoenix, LangSmith).
                                ``hotato[otel]``

The checks themselves live in :mod:`hotato.turn_checks` (stdlib only).
See docs/integrations-pipecat-livekit.md and docs/OTEL-EXPORT.md.
"""
