"""Read YAML with PyYAML without letting a small file grow into a huge one.

An alias (``*name``) repeats a part of the file. Aliases of aliases multiply,
so a few hundred bytes can stand for gigabytes. Ordinary aliases are fine; a
file is refused, before anything is built, when its written-out size is far
beyond both a fixed allowance and its own length.
"""
from __future__ import annotations

from typing import Any, Dict, List

MAX_EXPANDED = 1_000_000   # characters and values, once every alias is written out
MAX_TAG_PREFIX = 200       # a %TAG prefix is copied into every value that uses it


class YamlTooLarge(ValueError):
    """The file is too large once its aliases are written out, or contains itself."""


def _size(node: Any, done: Dict[int, int], open_: set) -> int:
    """Values plus characters of ``node`` with every alias written out. Each
    node is visited once, so counting is cheap however large the answer."""
    key = id(node)
    if key in done:
        return done[key]
    if key in open_:
        raise YamlTooLarge("an alias repeats the part it stands in")
    open_.add(key)
    value = node.value
    if isinstance(value, str):
        n = 1 + len(value)
    else:
        n = 1
        for child in value:
            for part in (child if isinstance(child, tuple) else (child,)):
                n += _size(part, done, open_)
    open_.discard(key)
    done[key] = n
    return n


def load_all(yaml: Any, text: str) -> List[Any]:
    """``yaml.safe_load_all`` as a list, with the size check. ``yaml`` is the
    imported PyYAML module."""
    loader = yaml.SafeLoader(text)
    limit, total, docs = max(MAX_EXPANDED, 4 * len(text)), 0, []
    try:
        while loader.check_node():      # has read the document's %TAG lines, not its values
            if any(len(p) > MAX_TAG_PREFIX for p in loader.tag_handles.values()):
                raise YamlTooLarge("a %TAG prefix is too long")
            node = loader.get_node()
            total += _size(node, {}, set())
            if total > limit:
                raise YamlTooLarge("the file is too large once its aliases are written out")
            docs.append(loader.construct_document(node))
    finally:
        loader.dispose()
    return docs


def load(yaml: Any, text: str) -> Any:
    """``yaml.safe_load`` with the size check."""
    docs = load_all(yaml, text)
    if len(docs) > 1:
        raise ValueError("expected one document, but found more than one (---)")
    return docs[0] if docs else None
