"""Check every two-channel WAV in a folder and export each result over OTLP.

    pip install 'hotato[otel]'
    export OTEL_EXPORTER_OTLP_ENDPOINT=...   # see docs/OTEL-EXPORT.md
    python examples/otel-export/export_otel.py recordings/

Prints one line per call with its trace id; exits 1 when any call failed a
check, so it can gate a CI job as well.
"""

import glob
import os
import sys

from hotato.integrations.otel import export_many
from hotato.turn_checks import check_recording


def main(folder: str) -> int:
    paths = sorted(glob.glob(os.path.join(folder, "*.wav")))
    reports = [check_recording(p, label=os.path.basename(p)) for p in paths]
    for report, trace_id in zip(reports, export_many(reports)):
        status = "PASS" if report.passed else "FAIL"
        print(f"{status} {report.label}  trace {trace_id}")
    return 0 if all(r.passed for r in reports) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "."))
