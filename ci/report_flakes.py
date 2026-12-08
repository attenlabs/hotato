"""Name every flake a CI pytest run recorded (tests/conftest.py writes them to
$HOTATO_FLAKE_LOG): one warning annotation each and a line in the job summary.
A flake does not fail the run; it is listed in tests/QUARANTINE.md and fixed."""
import os
import sys

path = sys.argv[1]
flakes = sorted(set(open(path, encoding="utf-8").read().split())) if os.path.exists(path) else []
for node in flakes:
    print(f"::warning title=flaky test (passed on its retry)::{node}")
summary = os.environ.get("GITHUB_STEP_SUMMARY")
if flakes and summary:
    with open(summary, "a", encoding="utf-8") as fh:
        fh.write("### Flaky tests (passed only on the retry)\n\n")
        fh.writelines(f"- `{n}`\n" for n in flakes)
        fh.write("\nList each in tests/QUARANTINE.md with an owner.\n")
print(f"{len(flakes)} flaky test(s)")
