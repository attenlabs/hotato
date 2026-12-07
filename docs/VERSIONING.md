# Versioning and deprecation

How Hotato versions what it ships, what counts as a breaking change, and how
long something deprecated keeps working. It covers the package (CLI, Python API,
JSON outputs, MCP server) and the console's machine API.

## The package

Hotato follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html):
`MAJOR.MINOR.PATCH`. A patch release fixes bugs, a minor release adds features
without breaking anything public, and only a major release removes or changes
something public in an incompatible way.

The public surface is:

- every command and flag on the public surface of `hotato describe --format json`
  (the commands `hotato --help` lists), with its exit codes;
- every JSON document that carries a schema id (the run envelope, contracts,
  counterexamples, test runs): a field is never removed or retyped
  within one schema id, and new fields are additive;
- the names exported from the top-level `hotato` package and listed in
  [`API.md`](API.md);
- the MCP server's tool names and their arguments.

`hotato lab <command>` is the faster-moving surface: its commands can change in a
minor release, after the deprecation notice below. Every command name that
worked before 1.17 still runs unchanged.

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

<a id="hosted-api"></a>

## Hosted API

The console's machine API is versioned in its path: `/api/v1/...`. Its
reference is [`CLOUD-API.md`](retired/CLOUD-API.md), generated from the OpenAPI
document.

Within `v1` we only make additive changes: new endpoints, new optional request
fields, new response fields, new error codes for new failure cases. Clients must
ignore response fields they do not know (the server already ignores unknown
request fields).

A breaking change ships as a new version (`/api/v2`), side by side with `v1`.
`v1` will then keep working for at least 12 months. During that window, its
responses will carry `Deprecation` and `Sunset` headers (RFC 8594), and
workspace owners will be told by email when it starts and 30 days before it ends.
