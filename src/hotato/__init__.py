"""hotato: your voice agent talks over people. hotato has the timestamps. It finds
where on your real calls, names the setting to check, and replays the caller against your agent in CI.

Five commands, one loop, on two-channel call audio:

* ``hotato check``: score a call and list every talk-over, missed barge-in,
  dead-air gap and slow reply, each with its timestamp and an id;
* ``hotato scan --from vapi|retell|twilio``: pull recent calls and score them;
* ``hotato pin``: save a finding as a contract file in your repository;
* ``hotato prove``: re-check the pinned contracts; the CI gate;
* ``hotato init``: add the GitHub Action and the starter files.

Measured from the audio, one channel per party; turn-timing findings use no
LLM, so the same recording gives the same verdict. Free (MIT), zero-dependency and
offline. The numbers are timing measurements with an exposed method and an
explicit ceiling; there is no accuracy percentage.
"""

from ._engine.vad import register_neural_backend as _register_neural_backend
from .core import LIMITS, SUITE_ID, run_single, run_suite
from .neural import build_silero_backend as _build_silero_backend

# Register the OPTIONAL, non-reference neural VAD backend (Silero VAD, MIT). This
# only stores the factory reference: the model and its extra are imported lazily,
# and only if backend="neural" is actually requested -- so importing hotato stays
# zero-dependency and the energy reference path is untouched. With the [neural]
# extra absent, a neural request raises a clean BackendUnavailable (never a silent
# fallback to energy that could change a published number).
_register_neural_backend(_build_silero_backend)

# Register the OPTIONAL, non-reference diarizer backends (the mono-scorability
# front-end). Same discipline as the neural seam: this only stores the factory
# references by name -- each model and its extra ([diarize] / [diarize-sortformer]
# / [diarize-hosted]) is imported lazily, and only if a diarized run
# (hotato run --mono call.wav --diarize [--diarizer ...]) is actually requested.
# Importing hotato stays zero-dependency and the dual-channel reference is
# untouched. With the extra absent, a diarized request raises a clean
# BackendUnavailable (never a silent fallback that scores raw mono).
from .diarize import (  # noqa: E402
    build_pyannote_backend as _build_pyannote_backend,
)
from .diarize import (
    build_pyannoteai_backend as _build_pyannoteai_backend,
)
from .diarize import (
    build_sortformer_backend as _build_sortformer_backend,
)
from .diarize import (
    register_diarizer_backend as _register_diarizer_backend,
)

_register_diarizer_backend("pyannote", _build_pyannote_backend)
_register_diarizer_backend("sortformer", _build_sortformer_backend)
_register_diarizer_backend("pyannoteai", _build_pyannoteai_backend)

# Version lockstep: this literal MUST match pyproject.toml's `version` (and
# server.json, CITATION.cff, llms.txt, CHANGELOG.md -- see
# docs/RELEASE-CHECKLIST.md). It is deliberately a literal, not derived from
# importlib.metadata: the suite runs from uninstalled source trees (conftest
# prepends src/ to sys.path; CI runs an extracted sdist), where dist-info is
# absent or can describe a DIFFERENT installed copy than the code executing.
# tests/test_version_lockstep.py enforces the match; 0.4.0 shipped
# self-reporting 0.3.1 because nothing did.
__version__ = "2.10.0"

__all__ = ["run_single", "run_suite", "LIMITS", "SUITE_ID", "__version__"]
