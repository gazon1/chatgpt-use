# ADR 0011 — the shared process library lives in `gazon1/pgroups`

- **Status:** accepted
- **Date:** 2026-12-10
- **Issues:** #95, #96 (the design references), `gazon1/pgroups` #2, #3 and #4
- **Builds on:** ADR 0007 (the package, its version and its suite), ADR 0010
  (the synchronous supervisor and no cgroup)
- **Amends:** ADR 0007, in ONE decision only - where the package lives. Every
  other decision of ADR 0007 stands as it was written.
- **Amended by:** ADR 0012 - in ONE decision only: the dependency of this
  package on the library, and the name the library is published under.

## Context

`gazon1/pgroups` #4 is the move of the package, and #95 and #96 say that the
implementation of the contract is tracked in `gazon1/pgroups` #2 and #3 and
is not to be duplicated here. The package was developed in this repository -
the place the move names as its SOURCE - so the copy that is here is the
thing that moves.

## Decision

### The library lives in `gazon1/pgroups`, and this repository keeps the contract

The modules, their real-process tests and their contracts moved as they
were - a MOVE and not a rewrite - in `gazon1/pgroups` #9, merged on
2026-12-10. The contract ADR 0010 settled is the contract that was
implemented, and there is ONE implementation of it.

What stays here is the CONTRACT and the CONSUMERS: the ADRs that say why the
contract is what it is, the documents that describe it, and the code of
`chatgpt-use` and `agent-isolation` until they pin the released artifact.
The package's own README and CHANGELOG went with the package, because they
are its documentation and not this repository's.

### The gate of this repository does not reach into the package any more

The package is a project of its own, and it is gated by its own: the
formatting, the lint, the type check, the real-process tests and the wheel
and sdist smoke test run in `gazon1/pgroups` on every change, on Linux and
Python 3.12 - the range both consumers need and the range the tests cover.
The smoke test also pins the EMPTY runtime dependency list by reading the
metadata of the wheel it built.

The licence travels with the code: the package ships the MIT licence of the
repository it was cut out of, and the copyright holder is the same one.

### The copy is removed here, and the release is not waited for

`gazon1/pgroups` #4 step 8 used to make the removal of the copy wait for the
consumers to use the released artifact. It was amended on 2026-12-10: the
copy goes once the destination carries the library and nothing here needs
it.

Nothing needs it: `chatgpt-use` does not depend on the package and does not
import it - a published wheel must not depend on an unpublished one - and
the repository's test suite does not rely on its source path. The consumers
pin the released version instead: chatgpt-use #85 and agent-isolation #86,
both waiting for the release that `gazon1/pgroups` #4 step 7 publishes.

The two PRs land in that order - the move first, the removal second - so the
library is never absent from both repositories at once, and neither
repository holds a second implementation while the other one waits.

## Consequences

- **There is one implementation, and it is in the repository that owns
  it.** The mechanics backlog is `gazon1/pgroups` #2 and #3, the extraction
  and the release are #4, and this repository tracks the design references
  (#95 and #96) and the consumer wiring (chatgpt-use #85,
  agent-isolation #86).
- **This repository no longer builds the package.** The gate loses the
  `process-kit-wheel` step and the package's suite; the package gains a CI
  of its own that runs the same checks on the same real processes.
- **The ADRs that describe the contract stay here**, because they are the
  reason the contract is what it is: ADR 0007 (the package and its API),
  ADR 0008 (the platform backend) and ADR 0010 (the synchronous supervisor
  and no cgroup).
- **#95 and #96 are NOT closed by the move.** They are the design
  references for the contract, they stay open as they are, and their
  `Disposition` sections say the same.

## Rejected

- **A second implementation in this repository** - that is what #95's update
  forbids, and two copies of a lifecycle are where the bugs were found
  before.
- **A rewrite in the destination** - #4 says "Do not reimplement the package
  from scratch", and a rewrite would change the contract while moving it.
- **A copy that stays until the consumers are wired** - #4 step 8 was
  amended instead, and the reason stands: the copy is not a dependency of
  anything, and keeping it would keep two copies of the library alive - the
  second implementation the issues forbid, and the one that goes stale while
  the destination keeps changing.
- **A dependency on the package from this repository** - the package is not
  published yet, and a published wheel that declared an unpublished
  dependency would break the installation of the published wheel. (ADR 0012
  is the answer: the dependency exists, and the library is published to the
  index under the name `gazon-process-kit` before this package is.)

## Next

- `gazon1/pgroups` #4 step 7 - the immutable release, published from the
  destination.
- chatgpt-use #85 - the wiring of the call sites, against the released
  version, with a parity test before the old implementation goes.
- agent-isolation #86 - the same, on the other side.
