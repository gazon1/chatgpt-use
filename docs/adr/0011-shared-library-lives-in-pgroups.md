# ADR 0011 — the shared process library lives in `gazon1/pgroups`

- **Status:** accepted
- **Date:** 2026-12-10
- **Issues:** #95, #96 (the design references), `gazon1/pgroups` #2, #3 and #4
- **Builds on:** ADR 0007 (the package, its version and its suite), ADR 0010
  (the synchronous supervisor and no cgroup)
- **Amends:** ADR 0007, in ONE decision only - where the package lives. Every
  other decision of ADR 0007 stands as it was written.

## Context

ADR 0007 made the shared process library a project of its own, and it put it
in THIS repository while its name and its owner were still open - the
question was #86, and the answer was not taken yet. The two decisions that
came after it settled that question:

- `gazon1/pgroups` #1 is the epic of the extraction, and `gazon1/pgroups`
  #4 is the move itself: "Move the neutral package modules and their
  focused real-process tests from `chatgpt-use/packages/process-kit` into a
  conventional src-layout project here", with "Do not reimplement the
  package from scratch" and "Remove the copied package from chatgpt-use
  only after both consumers use the released artifact and the repository
  test suite no longer relies on its source path".
- #95 and #96 carry an update from 2026-12-08: the implementation work is
  tracked in `gazon1/pgroups` #2 and #3, this repository is not to hold a
  second implementation of it, and the two issues stay open as the design
  references they are.

So the library was developed here for a while, and the place it was
developed in was the place the move plan named as its SOURCE. The plan
carried a condition with it, and the condition has two halves: the release
the consumers pin (step 7) and the repository test suite that no longer
relies on the source path (step 8). The second half is settled - the tests
moved with the modules they test. The first half is the destination's own:
a release is cut from `gazon1/pgroups`, and nothing in this repository may
depend on an unpublished package, so the consumers keep their own capture
until they pin the released version.

## Decision

### The library lives in `gazon1/pgroups`, and this repository keeps the contract

The modules, their real-process tests and their contracts moved to
`gazon1/pgroups` #9 as they were: a MOVE and not a rewrite, so the contract
ADR 0010 settled is the contract that was implemented, and there is ONE
implementation of it - the one in the repository that owns it.

The move is a PULL REQUEST, and it is read on the branch it carries: the
package is at the root of `gazon1/pgroups` on `feat/move-process-kit-here`,
with its `pyproject.toml`, its `src/process_kit`, its tests and its own CI,
and it lands on the destination's default branch when #9 is merged. So the
destination's default branch does NOT carry the package until that PR is
merged, and the two PRs land in that order: `gazon1/pgroups` #9 first, this
one second. A reader that looks at the destination's default branch alone
will not find the library there yet, and that is the order of the two
merges rather than a gap in the move.

What stays here is the CONTRACT and the CONSUMERS: the ADRs that say why
the contract is what it is, the documents that describe it, and the code of
`chatgpt-use` and `agent-isolation` until they pin the released artifact.
The package's own README and CHANGELOG went with the package, because they
are its documentation and not this repository's.

### The gate of this repository does not reach into the package any more

The package is a project of its own, and it is gated by its own: the
formatting, the lint, the type check, the real-process tests and the wheel
and sdist smoke test run in `gazon1/pgroups` on every change, on Linux and
Python 3.12 - the range both consumers need and the range the tests cover.
The smoke test also pins the EMPTY runtime dependency list by reading the
metadata of the wheel it built: the package is the standard library and
nothing else, and a dependency that crept in would fail there.

The licence travels with the code: the package ships the MIT licence of the
repository it was cut out of, and the copyright holder is the same one.

### The consumers pin a RELEASED version, and not this repository

A published wheel must not depend on an unpublished one, so
`chatgpt-use` does not depend on the package and does not import it: the
wiring of its call sites is chatgpt-use #85, and it waits for the released
version that `gazon1/pgroups` #4 step 7 publishes. Until then
`chatgpt-use` keeps its own bounded capture and its own diagnostics, and
`agent-isolation` keeps its own environment policy, its own dry run and its
own exit codes - the library owns none of that.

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
  references for the contract, and they stay open as they are.
- **The two PRs land in that order.** `gazon1/pgroups` #9 carries the
  package, and this repository's PR removes the copy - so #9 merges first,
  and the library is never absent from both repositories at once. Neither
  repository holds a second implementation while the other one waits.

## Rejected

- **A second implementation in this repository** - that is what #95's update
  forbids, and two copies of a lifecycle are where the bugs were found
  before.
- **A rewrite in the destination** - #4 says "Do not reimplement the package
  from scratch", and a rewrite would change the contract while moving it.
- **A copy that stays until the consumers are wired** - the repository test
  suite no longer relies on the source path, and nothing here depends on
  the package, so the copy that stayed would be the second implementation
  the issues forbid.
- **A dependency on the package from this repository** - the package is not
  published yet, and a published wheel that declared an unpublished
  dependency would break the installation of the published wheel.

## Next

- `gazon1/pgroups` #4 step 7 - the immutable release, published from the
  destination.
- chatgpt-use #85 - the wiring of the call sites, against the released
  version, with a parity test before the old implementation goes.
- agent-isolation #86 - the same, on the other side.
