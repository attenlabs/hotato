# Versioning and deprecation

How Hotato versions what it ships, what counts as a breaking change, and how
long something deprecated keeps working. It covers the package (CLI, Python API,
JSON outputs).

## The package

Hotato follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html):
`MAJOR.MINOR.PATCH`. A patch release fixes bugs, a minor release adds features
without breaking anything public, and only a major release removes or changes
something public in an incompatible way.

The public surface is:

- every command and flag on the public surface of `hotato describe --format json`
  (the commands `hotato --help` lists), with its exit codes;
- every JSON document that carries a schema id (the run envelope, contracts,
  scan candidates): a field is never removed or retyped
  within one schema id, and new fields are additive;
- in Python, the names the top-level `hotato` package exports (`hotato.__all__`):
  `run_single`, `run_suite`, `LIMITS`, `SUITE_ID` and `__version__`.

No other Python name is covered, `hotato.sdk` and the modules [`API.md`](API.md) describes
included.

Commands removed in 2.0.0 print one line naming what replaced them
([`RETIRED.md`](RETIRED.md)).

## Deprecation

When something public is going away:

1. The CHANGELOG's **Deprecated** section names it, the release it was
   deprecated in, and what to use instead.
2. From the release that deprecates it, using it will print a one-line warning
   on stderr naming the replacement. JSON on stdout will not change, so
   pipelines keep parsing.
3. It keeps working for at least two further minor releases and at least 90 days.
4. It is removed only in a major release (a `lab` command: in a minor release
   once step 3 has passed), and that release's CHANGELOG lists the removal.

Security fixes can shorten this when keeping the old behaviour would leave
users exposed; the CHANGELOG says so when it happens.

The removals of 2.0.0 on 8 December 2026 broke this rule: the commands had been deprecated
in 1.26.0, one day earlier. The rule holds from now on.
