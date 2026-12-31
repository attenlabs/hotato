"""docs/ADAPTER-STATUS.md names every stack `hotato scan --from` can pull.

capture.PULL_STACKS is the ground truth for the pull adapters; if a stack is
added there without an entry on the page, this fails instead of the page
silently falling behind the code.
"""
import os

from hotato import capture

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_adapter_status_names_every_pull_stack():
    with open(os.path.join(ROOT, "docs", "ADAPTER-STATUS.md"),
              encoding="utf-8") as fh:
        page = fh.read().lower()
    missing = [stack for stack in capture.PULL_STACKS if stack not in page]
    assert missing == [], (
        "docs/ADAPTER-STATUS.md has no entry for pull stack(s): "
        + ", ".join(missing))
