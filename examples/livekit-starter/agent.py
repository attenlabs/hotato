"""A minimal LiveKit voice agent. Add your STT, LLM and TTS to AgentSession."""

from livekit import agents
from livekit.agents import Agent, AgentSession


class Assistant(Agent):
    def __init__(self) -> None:
        super().__init__(instructions="You are a helpful voice assistant.")


async def entrypoint(ctx: agents.JobContext) -> None:
    session = AgentSession()  # stt=..., llm=..., tts=..., vad=...
    await session.start(room=ctx.room, agent=Assistant())


if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
