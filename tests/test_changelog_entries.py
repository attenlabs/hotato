"""Each change stands once in the changelog, under the version that has it.

``CHANGELOG.md`` keeps the lines of both sides on a merge (``.gitattributes``),
so an entry that was reworded or moved on one side comes back unless somebody looks.
"""

import os
import re
from collections import Counter

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "CHANGELOG.md")


def test_the_newest_entries_stand_once():
    with open(PATH, encoding="utf-8") as fh:
        sections = re.split(r"(?m)^(?=## )", fh.read())[1:]
    names = [s.split("\n", 1)[0].split("]")[0] for s in sections]
    assert not [n for n, count in Counter(names).items() if count > 1]
    # The two newest together: an entry of the released one is not new again.
    starts = Counter(line[:45] for s in sections[:2] for line in s.split("\n")[1:]
                     if line.startswith(("- ", "**")) and not line.startswith("**Read this"))
    assert not [s for s, count in starts.items() if count > 1]
