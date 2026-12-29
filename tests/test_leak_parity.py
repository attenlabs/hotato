"""Two different inclusive boundaries in the two-channel check, on real PCM."""

import random
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from hotato import scan
from hotato._engine import audio


class LeakParity(unittest.TestCase):
    def check_call(self, caller, agent, judged):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "leak.wav")
            with wave.open(path, "wb") as wav:
                wav.setparams((2, 2, 8000, 0, "NONE", "NONE"))
                wav.writeframes(b"".join(struct.pack("<hh", c, a)
                                         for c, a in zip(caller, agent)))
            backends = (None, audio._np) if audio._np is not None else (None,)
            for np in backends:
                with patch.object(audio, "_np", np), patch.object(scan, "_np", np):
                    result = scan.scan_recording(path)["signal_check"]
                self.assertIs(result["judged"], judged, result)
                if not judged:
                    self.assertEqual(result["faults"][0]["code"], "crosstalk")

    def test_speech_over_leak(self):
        # These two magnitudes give sqrt(mean square) and mean square ** .5
        # one bit apart. The -19.5 dB copy gives a -18 dB removal gain, so
        # equal loud sections put the caller exactly 18 dB above the leak.
        agent = [6068, 4929, -6068, -4929] * 8000 + [0] * 8000
        leak = [round(x * 10 ** (-19.5 / 20)) for x in agent[:20000]]
        for delta in (-1, 0, 1):
            with self.subTest(delta=delta):
                x = 6068 + delta
                caller = leak + [x, 4929, -x, -4929] * 4000 + [0] * 4000
                self.check_call(caller, agent, judged=delta >= 0)

    def test_waveform_copy(self):
        # Three matching signs per four give correlation exactly 0.5.
        # An agent-only tail outside the measurement window must not dilute it.
        rng = random.Random(0)
        both = [rng.choice((-8192, 8192)) for _ in range(4096)]
        agent = both + [0] * 3000 + [8192] * 800
        for delta in (-1, 0, 1):
            with self.subTest(delta=delta):
                caller = [x if i % 4 else -x for i, x in enumerate(both)] + [0] * 3800
                caller[1] += delta if caller[1] > 0 else -delta
                self.check_call(caller, agent, judged=delta < 0)
