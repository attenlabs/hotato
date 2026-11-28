"""A Pipecat Evals test with hotato's turn-taking checks added: ONE line.

Run your bot (e.g. `python bot.py` on the dev runner's /ws route), then:

    pip install 'hotato[pipecat]' pytest pytest-asyncio
    BOT_URL=ws://localhost:7860/ws pytest examples/pipecat-eval -q

The scenario is an ordinary Pipecat Evals file in AUDIO mode (the user's
turns are spoken to the bot), recorded with record_path as usual. hotato
writes a two-channel copy next to the recording and fails the test on
talk-over, an un-yielded barge-in, or dead air. See
docs/integrations-pipecat-livekit.md.
"""

import os
from pathlib import Path

import pytest

pytest.importorskip("pipecat.evals.session")

from pipecat.evals.scenario import EvalScenarioFile  # noqa: E402
from pipecat.evals.session import EvalSession  # noqa: E402

from hotato.integrations.pipecat import turn_taking  # noqa: E402

BOT_URL = os.environ.get("BOT_URL", "ws://localhost:7860/ws")
SCENARIOS = Path(__file__).with_name("scenarios.yaml")


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", EvalScenarioFile.load(SCENARIOS).scenarios,
                         ids=lambda s: s.name)
async def test_scenario(scenario, tmp_path):
    session = EvalSession.from_scenario(
        scenario, BOT_URL, record_path=str(tmp_path / "conversation.wav"))
    with turn_taking(max_dead_air_sec=4.0, label=scenario.name):  # <- the added line
        result = await session.run()
    assert result.passed, result
