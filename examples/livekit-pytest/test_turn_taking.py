"""A LiveKit Agents audio test with hotato's turn-taking checks: ONE line.

LiveKit records an AgentSession that runs with audio inside a job context as
a two-channel file (user ch0, agent ch1). hotato reads that file. A
text-only `session.run(user_input=...)` test has no audio to measure, so
this example joins a room and uses LiveKit's fake_job_context.

    pip install 'hotato[livekit]' pytest pytest-asyncio
    export LIVEKIT_URL=... LIVEKIT_API_KEY=... LIVEKIT_API_SECRET=...
    pytest examples/livekit-pytest -q

Replace `my_agent.MyAgent` and the session's models with your own; drive the
caller side however your tests already do (a simulated participant, a
recorded caller track published into the room, or hotato's own LiveKit
caller, see docs/retired/LIVEKIT-CALLER-SESSION.md). See
docs/integrations-pipecat-livekit.md.
"""

import os

import pytest

pytest.importorskip("livekit.agents")
if not os.environ.get("LIVEKIT_URL"):
    pytest.skip("set LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET",
                allow_module_level=True)

from livekit import api, rtc  # noqa: E402
from livekit.agents import AgentSession  # noqa: E402
from livekit.agents.testing import fake_job_context  # noqa: E402

from hotato.integrations.livekit import RECORD_AUDIO_ONLY, assert_turn_taking  # noqa: E402


def _token(room: str) -> str:
    return (api.AccessToken()
            .with_identity("agent-under-test")
            .with_grants(api.VideoGrants(room_join=True, room=room))
            .to_jwt())


@pytest.mark.asyncio
async def test_agent_turn_taking():
    from my_agent import MyAgent, build_session_kwargs  # your code

    async with rtc.Room() as room:
        await room.connect(os.environ["LIVEKIT_URL"], _token("hotato-test"))
        with fake_job_context(room=room):
            session = AgentSession(**build_session_kwargs())
            await session.start(agent=MyAgent(), room=room, record=RECORD_AUDIO_ONLY)
            await drive_the_caller(room)                     # your caller, as today
            await assert_turn_taking(session, max_dead_air_sec=4.0)  # <- the added line


async def drive_the_caller(room):  # pragma: no cover - replace with yours
    raise NotImplementedError("publish the caller's audio into the room here")
