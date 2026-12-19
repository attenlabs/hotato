"""Fixed, paired synthetic timing probes. No recorded voices or downloads."""
from . import simulate_channel as channel
from ._engine.audio import write_wav
from .simulate_voices import speech_shaped

RATE = 16000
SEEDS = (33, 34)
STEPS = (
    ("clean", 0),
    *(("snr_db", db) for db in (30, 20, 15, 10, 0)),
    *(("leak_db", db) for db in (-60, -35, -15)),
    *(("caller_db", db) for db in (-20, -35, -50)),
    ("phone_hz", 8000),
    *(("pause_ms", ms) for ms in (100, 250, 400)),
)


def step_name(axis, value):
    return "clean" if axis == "clean" else f"{axis}_{value}"


def _mask(voice, segments):
    track = [0.0] * len(voice)
    for start, end in segments:
        span = slice(round(start * RATE), round(end * RATE))
        track[span] = voice[span]
    return track


def _telephone(track):
    limited = channel.band_limit(track, RATE, "narrowband")
    return channel.g711_roundtrip(channel.resample_linear(limited, RATE, 8000), "mulaw")


def render(inputs, sweep):
    """Write WAVs and yield their exact labels, changing one factor at a time."""
    n = round(2.6 * RATE)
    voices = [speech_shaped(n, RATE, f0=pitch, seed=seed)
              for pitch, seed in zip((210, 130), SEEDS)]
    noise = [channel.noise_bed("white", n, RATE, seed + 100) for seed in SEEDS]
    for axis, value in STEPS if sweep else STEPS[:1]:
        step = step_name(axis, value)
        for yields in (True, False):
            sid = step + ("-yield" if yields else "-hold")
            caller = [[0.5, 1.7 if yields else 0.75]]
            agent = [[0.1, 0.75], [2.0, 2.45]] if yields else [[0.1, 2.6]]
            if axis == "pause_ms" and yields:
                caller = [[0.5, 0.95], [0.95 + value / 1000, 1.7]]
            tracks = [_mask(voices[0], caller), _mask(voices[1], agent)]
            rate = RATE
            if axis == "snr_db":
                tracks = [channel.mix_at_snr(x, bed, value, RATE) for x, bed in zip(tracks, noise)]
            elif axis == "leak_db":
                gain = channel.db_to_amp(value)
                tracks = [[a + gain * b for a, b in zip(x, y)] for x, y in zip(tracks, reversed(tracks))]
            elif axis == "caller_db":
                tracks[0] = channel.gain(tracks[0], value)
            elif axis == "phone_hz":
                rate = value
                tracks = [_telephone(x) for x in tracks]
            write_wav(str(inputs / (sid + ".wav")), rate, tracks)
            yield {
                "id": sid, "synthetic": True, "step": step, "sample_rate": rate,
                "duration_sec": n / RATE, "caller_onset_sec": 0.5, "expected": {"yield": yields},
                "reference_render": {
                    "caller_segments_sec": caller, "agent_segments_sec": agent,
                    **({"caller_offset_sec": 1.7, "agent_response_onset_sec": 2.0} if yields else {}),
                },
            }
