"""Selection for tests that expect exactly one result."""


def only(iterable):
    matches = list(iterable)
    if len(matches) != 1:
        raise AssertionError(f"expected exactly one match, got {matches!r}")
    return matches[0]
