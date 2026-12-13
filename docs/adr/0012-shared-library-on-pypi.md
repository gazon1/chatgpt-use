# ADR 0012 — the shared library is published to PyPI as `gazon-process-kit`

- **Status:** accepted
- **Date:** 2026-12-13
- **Issues:** #85 (the wiring), #95 and #96 (the design references)
- **Builds on:** ADR 0007 (the package, its version and its suite), ADR 0010
  (the synchronous supervisor and no cgroup), ADR 0011 (where the package
  lives)
- **Amends:** ADR 0011, in ONE decision only - the dependency of this
  package on the shared library. Every other decision of ADR 0011 stands as
  it was written.

## Context

chatgpt-use #85 wires the shared process library (`gazon1/pgroups`, ADR
0011) into the Shell adapter, so the library is a RUNTIME dependency of this
package for the first time. The dependency is pinned the hard way: the
immutable wheel of the library's GitHub release, by URL and by SHA256, and
`uv.lock` records that hash.

That pin is right for the tree that is developed and tested - the tests run
against exactly the artifact the pin names - and it cannot be published:

- **PyPI rejects a direct reference in the metadata.** Warehouse validates
  every uploaded artifact and refuses one whose own metadata declares a
  direct dependency (`warehouse/forklift/legacy.py`,
  `_validate_artifact_dependencies`: "Reject an artifact whose own metadata
  file declares a direct dependency"). The upload fails with `HTTP 400` and
  the message `Invalid value for requires_dist`. `pip` can install such a
  requirement; the index cannot SERVE it.
- **The name the package has cannot be taken.** `process-kit` on PyPI belongs
  to another project (`botify-labs/pkit` 0.1.0), so the shared library cannot
  publish under the name it has in `gazon1/pgroups`.
- **ADR 0011's rule stands:** a published wheel must not depend on an
  unpublished one.

So the dependency needs a distribution that an index can serve, under a name
this project owns, at an exact version - and the tree that is developed must
keep installing the exact artifact the tests ran against.

## Decision

### The distribution name on PyPI is `gazon-process-kit`; the import name does not change

The import name is the CONTRACT (ADR 0010) and stays `process_kit`; nothing
in this repository imports it under another name. The name on the index is
the distribution name, and it is scoped to the owner: `gazon-process-kit` is
free on PyPI, says whose library it is, and cannot be confused with the
unrelated project that holds the shorter name.

The wheel the index serves is the library's own wheel, built by the
library's own gate in `gazon1/pgroups` (ADR 0011): the same code, the same
contract suite, published under the distribution name this ADR fixes.

### The published requirement is EXACT: `gazon-process-kit==0.3.0`

A range would make the behaviour of an installation a function of the day
it was installed, which is the reason every pin in this project is exact.
The content is pinned too: an upload is immutable - a file cannot be
replaced under a version that exists - and the SHA256 of the artifact this
repository develops against is recorded in `uv.lock` and below.

### The development tree keeps the pinned artifact; the publish build names the distribution

The tree that is developed and tested keeps the direct reference, because
`gazon-process-kit` is not on PyPI yet and the tests must run against the
exact wheel the pin names. The artifact that is PUBLISHED must name the
distribution the index serves, so `scripts/prepare-pypi-build.py` performs
that one rewrite, and the release workflow runs it before the build. The
checkout the release runs in is disposable, so the rewrite happens there and
nowhere else; a developer's tree is never rewritten by the release.

The workflow then checks the artifact it is about to upload: the metadata of
the built wheel must carry `gazon-process-kit==0.3.0` and no direct
reference. A build that still carries the URL fails the release instead of
failing at the index with a 400.

### The release waits for the library to be on the index

The `verify` job of the release installs the published release, and that
installation needs `gazon-process-kit==0.3.0` from PyPI. Until the library
is published there, the release cannot be verified, and the release is not
cut. This is ADR 0011's rule applied to the first release that depends on
the library: publishing `chatgpt-use` before the library is on the index
would publish a wheel that cannot be installed.

## Consequences

- **The library publishes under a new distribution name.** The change lives
  in `gazon1/pgroups`: the wheel it builds is `gazon_process_kit` 0.3.0 and
  it is uploaded to PyPI. The import name stays `process_kit`, so no import
  in either repository changes.
- **The version and the content stay pinned.** `uv.lock` records the SHA256
  of the artifact this repository develops against
  (`b89255d90edb8e21ecad65ea9c7d886819dc8b56efd5a0e6e3ed2c19402bea9f`),
  and the published requirement names the version exactly.
- **The release workflow gained one step and one check.** The rewrite, and
  the refusal to publish an artifact whose metadata still carries a direct
  reference.
- **This package cannot be published before the library is.** That is the
  rule of ADR 0011, and it is now visible in the release pipeline instead of
  in a 400 from the index.

## Rejected

- **A direct reference in the published metadata** - the index refuses to
  serve it, so the wheel could not be installed.
- **The name `process-kit` on PyPI** - it belongs to another project, and a
  name is not taken by asking nicely.
- **A version range instead of an exact pin** - the behaviour of an
  installation would depend on the day it was installed.
- **Vendoring the library into this wheel** - the library has its own wheel,
  its own gate and its own repository (ADR 0011), and a copy here is the
  second implementation every ADR of this series refuses.
- **Publishing the library's wheel from this repository** - the package is
  built and gated where it lives (ADR 0011); this repository only names it.

## Next

- `gazon1/pgroups` - build the wheel under the distribution name
  `gazon-process-kit` and publish 0.3.0 to PyPI.
- chatgpt-use #85 - the wiring, with this ADR as the publication rule.
