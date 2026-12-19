"""A small YAML file cannot grow into gigabytes through aliases of aliases."""
from __future__ import annotations

import pytest

yaml = pytest.importorskip("yaml")

from hotato import sim_test, yaml_load  # noqa: E402
from hotato.importers import _common  # noqa: E402
from hotato.yaml_load import YamlTooLarge, load, load_all  # noqa: E402


def bomb(depth: int, open_="[", close="]") -> str:
    lines = ["a0: &a0 [x, x, x, x, x, x, x, x, x]"]
    for i in range(1, depth):
        lines.append(f"a{i}: &a{i} {open_}" + ", ".join([f"*a{i - 1}"] * 9) + close)
    return "\n".join(lines) + "\n"


MERGE = "m0: &m0 {k: 1}\n" + "".join(
    f"m{i}: &m{i}\n  <<: [" + ", ".join([f"*m{i - 1}"] * 9) + "]\n" for i in range(1, 12))
LONG = "s: &s " + "y" * 50_000 + "\nall: [" + ", ".join(["*s"] * 2000) + "]\n"


@pytest.mark.parametrize("text", [bomb(8), bomb(40), MERGE, LONG, "a: &a [*a]\n"],
                         ids=["deep", "deeper", "merge-keys", "long-text", "itself"])
def test_a_file_that_grows_is_refused_at_once(text, monkeypatch):
    # One visit per written value or alias edge, never per expanded copy.
    limit = sum(isinstance(event, yaml.events.NodeEvent) for event in yaml.parse(text))
    size = yaml_load._size
    visits = 0

    def counted(node, done, open_):
        nonlocal visits
        visits += 1
        if visits > limit:  # pytest.fail cannot be wrapped as an input error
            pytest.fail("revisited an alias subtree")
        return size(node, done, open_)

    def no_construction(*args):
        pytest.fail("oversized document reached YAML construction")

    monkeypatch.setattr(yaml_load, "_size", counted)
    monkeypatch.setattr(yaml.SafeLoader, "construct_document", no_construction)
    with pytest.raises(YamlTooLarge):
        load(yaml, text)
    assert visits
    visits = 0
    with pytest.raises(sim_test.SimError):
        sim_test._parse_text(text, "case.yaml")
    assert visits
    visits = 0
    with pytest.raises(_common.ImportInputError):
        _common.parse_yaml_text(text, "case.yaml")
    assert visits


@pytest.mark.parametrize("text", [
    "", "a: 1\n", "base: &b {x: 1, y: [2, 3]}\none:\n  <<: *b\n  y: 4\ntwo: *b\n",
    "- &n name\n- *n\n", "d: 2026-12-17\n", "t: |\n  a\n  b\n",
])
def test_ordinary_files_read_as_before(text):
    assert load(yaml, text) == yaml.safe_load(text)


def test_several_documents_read_as_before():
    text = "a: 1\n---\nb: 2\n---\n"
    assert load_all(yaml, text) == list(yaml.safe_load_all(text))
    with pytest.raises(ValueError):
        load(yaml, text)


def test_a_long_tag_prefix_is_refused_before_it_is_copied():
    for text in ("%TAG ! tag:" + "x" * 50_000 + "\n---\n[" + "!a ," * 10_000 + "]\n",
                 "a: 1\n...\n%TAG !e! tag:" + "x" * 50_000 + "\n---\n[!e!a b]\n"):
        with pytest.raises(YamlTooLarge):
            load_all(yaml, text)
        with pytest.raises(sim_test.SimError):
            sim_test._parse_text(text, "case.yaml")
    plain = "%TAG !y! tag:yaml.org,2002:\n---\n[!y!str 1, !!int '2']\n"
    assert load(yaml, plain) == yaml.safe_load(plain) == ["1", 2]


def test_a_large_plain_file_is_not_refused():
    text = "".join(f"- {{id: {i}, says: hello}}\n" for i in range(60_000))
    assert len(text) > 1_000_000
    assert len(load(yaml, text)) == 60_000
