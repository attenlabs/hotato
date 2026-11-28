# OpenTelemetry export example

Send one call's hotato findings to Langfuse, Arize Phoenix, LangSmith or any
OTLP collector. Exact environment per tool: `docs/OTEL-EXPORT.md`.

```bash
pip install 'hotato[otel]'
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:6006      # e.g. a local Phoenix
hotato autopsy --demo --otel
```

From Python, after a turn-taking check:

```python
from hotato.turn_checks import check_recording

report = check_recording("session.wav", max_dead_air_sec=4.0)
report.to_otel()            # one trace; endpoint and headers from OTEL_* env
report.assert_ok()
```

`export_otel.py` in this folder does the same for every WAV in a folder.
