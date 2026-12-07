# The boundary map

Where every piece of the Python implementation lives, who owns which resource,
and which import direction `import-linter` enforces.

The *decision* — the runtime, the libraries, the lock primitive, the async
model — is in [ADR 0001](adr/0001-python-migration.md). This document is the
map of the package that decision produced: it changes when the package grows,
and it is short on purpose.

The behavior of every layer is fixed by
[`contract/contract.json`](contract/contract.json). The map says where the
code lives; the contract says what it does.

## The layers

```
cli
 ├─► application ─────────────► domain
 ├─► adapters/browser ─────────► infrastructure ─► domain
 ├─► adapters/tools ───────────► domain, application.ports, adapters.git, adapters.process.output
 ├─► adapters/git ─────────────► domain, adapters/process.output (a leaf)
 ├─► adapters/process ─────────► application.ports, domain
 └─► adapters/mcp, adapters/http ► application, domain
```

An arrow points from a layer to what it may import. The composition root
(`cli`) wires the adapters; the use cases (`application`) know the domain and
nothing else.

| Layer | Holds | May import |
|---|---|---|
| `domain` | The typed errors, the request and receipt states, the protocol-neutral models, the invariants. | nothing of the project |
| `application` | The use cases: ask, run, review, work, handoff, resume, cancel — plus the ports they declare. | `domain` |
| `adapters/browser` | The `chrome-use` subprocess adapter, the DOM probes, the conversation transport, the turn state machine. | `domain`, `infrastructure` |
| `adapters/tools` | The tool catalog and schemas, the filesystem/shell/search implementations, the permission and approval policy, and the dispatcher the agent loop and the MCP server call. | `domain`, `application.ports` (the interfaces it implements — never a use case), `adapters/git` (the one place git runs), `adapters/process.output` (the shared bounded capture) |
| `adapters/git` | The one place `git` runs: discovery and every command through the shared bounded runner, with hooks, filter drivers and redirectors neutralised. | `domain`, `adapters/process.output` (the shared bounded capture) |
| `adapters/process` | The one bounded-capture mechanism every subprocess owner shares (`output.py`, a leaf) and the `handoff` runner over it. The shared library's neutral contracts live in their own project (`packages/process-kit`, ADR 0007). | `application.ports` (the port it implements), `domain` |
| `adapters/mcp`, `adapters/http` | The MCP servers and the Anthropic-compatible endpoint. | `application`, `domain` |
| `infrastructure` | The receipt persistence, the surface lock, the paths, the update check, the process-wide SIGTERM owner (`infrastructure/lifecycle.py`, #36). | `domain` |
| `cli` | The Typer commands and the composition root. | everything — but only to wire |

The package root (`chatgpt_use/__init__.py`) holds the version, and every
layer may read it; a module beside it is a layer of its own, and the map has
to name it before anything may depend on it.

`chatgpt_use/composition.py` is the composition root: the one module that
builds the concrete adapters and hands them to the use cases. There is no DI
container, no service locator, no event bus and no plugin framework.

The `adapters` package holds one subpackage per outside thing:
`adapters/browser` (the ChatGPT window), `adapters/tools` (the local
filesystem, shell, search and skills), `adapters/git` (the one place `git`
runs), `adapters/process` (the bounded capture every subprocess owner shares),
and `adapters/mcp` with `adapters/http` (the two servers). **All of them are
implemented**: the tool surface and the agent workflows arrived with #17, the
remote MCP server with #18, and the browser channel with #15. What each holds
is the table above — there is no layer here that is a placeholder for a later
issue.

**One change is decided but not made.**
[ADR 0002](adr/0002-fastmcp-spike.md) decides that both MCP servers move to
PrefectHQ FastMCP: the protocol glue in `adapters/mcp` — the framing shim,
the catalog builder, the error plumbing, the token gate — goes, and the policy
layer (the body limits, the call cap, the refusal, the registry), the business
layer (the catalog, the executor) and the process layer (uvicorn, the signals,
the shutdown) stay. The migration is its own change; until it lands, this
document describes the SDK-based servers.

### The enforced contracts

`pyproject.toml` → `[tool.importlinter.contracts]` states the SAME permissions
the table above grants, as `import-linter` contracts: a layer's forbidden list
names everything it may not import, so `adapters/tools` is forbidden from
`application.agent_loop` and the other use cases while `application.ports`,
`adapters.git` and `adapters.process.output` are absent from its list — allowed,
not merely unmentioned. `application.ports` is the one part of the application
layer the tools may import: the interfaces they implement, not the use cases
that call them. `hk` runs `lint-imports` in the gate (`mise run check`, and CI).

The two descriptions have to agree, and `tests/python/test_layer_dependencies.py`
is what enforces that: it reads `pyproject.toml` and the real import graph and
fails when a forbidden list and this table disagree. The contracts are an allowlist: for every layer
they name everything the layer may **not** import, so a dependency the map
does not allow has to be written into `pyproject.toml` to exist at all. The
contracts are:

| Contract | Says |
|---|---|
| domain is self-contained | `domain` imports no adapter, no application layer, no CLI, no composition root, no infrastructure. |
| application depends on the domain only | `application` imports no adapter, no CLI, no composition root, no infrastructure. |
| infrastructure depends on the domain only | `infrastructure` imports no adapter, no application layer, no CLI, no composition root. |
| the browser adapter depends on the domain and the infrastructure only | The browser talks to the domain and to the durable state. It imports no other adapter — neither the tools nor the two servers — no application layer, no CLI, no composition root. |
| the tool adapter depends on the domain, the ports and the git facade only | The tools talk to the domain, to the ports they implement (`application.ports`), to the git facade (`adapters.git`) and to the shared bounded capture (`adapters.process.output`): no browser, no servers, no application use case, no durable state, no CLI, no composition root. |
| the git adapter depends on the domain only | The one place git runs is an outside thing with no project logic: it talks to the domain and to the shared bounded capture, and to nothing else — no tools, no servers, no application layer. |
| the process and auth adapters depend on the domain and the ports only | The subprocess runner and the token store implement the application's ports: they read `application.ports` and the domain, and they know no use case and no sibling adapter. |
| the protocol adapters depend on the application and the domain only | The MCP and the HTTP servers serve the use cases: they may import the application and the domain, never the browser, the tools or the durable state — and never each other. The two servers are separate outside things. |

The composition root is private to the CLI: every layer above forbids it, and
the CLI is the layer that is allowed to wire everything.

The contracts are the authority: they are what `lint-imports` enforces. The
table above is their readable copy, and the two are reviewed together.

`tests/python/test_import_contracts.py` breaks each edge of the table on
purpose — in a copy of the package, never in the tree — and expects the
contract that names it to break. A boundary that nothing breaks is a boundary
that is not enforced.

`tests/python/test_layer_dependencies.py` writes the same table as an
allowlist — for every layer, the layers it may depend on — and checks it
against the import graph of the tree: a layer that depends on something the
table does not allow fails, and a new module at the root of the package is a
layer of its own until the table names it. The forbidden lists of
`pyproject.toml` are checked against the same table, so they cannot fall
behind it.

`tests/python/test_architecture.py` keeps this document and the package in
step: a layer that appears in the tree without a row here fails the suite.

### The shared library's contracts

`packages/process-kit` holds the shared process library (ADR 0007): the
IDENTITY of a command (argv, cwd, environment, passed descriptors), the
POLICY of a supervised run (deadline, streams, byte caps, termination
strategy), the runner that owns the child, and the one typed result (bytes,
a return code and a closed set of outcomes).

It is its own project — its own `pyproject.toml`, its own contract suite and
its own wheel — and it imports nothing of this project. It is not a
dependency of `chatgpt-use` yet: it is not published, and #85 wires the call
sites to it once it has a registry to be pinned from.

### The ports

A `Protocol` appears only at a real external seam, and only once there are two
concrete uses of it:

| Seam | Port | Concrete implementation |
|---|---|---|
| The browser transport | the browser port the use cases talk to | `adapters/browser` (process, page, project_ui, conversation_title, conversation, turn) |
| The receipt store | read and write one receipt | `infrastructure` (receipt persistence) |
| The process runner | run one subprocess with a deadline | `adapters/browser/process.py` (the browser), `adapters/process/runner.py` (`handoff`, over the shared bounded capture) |
| The clock | the wall clock and the timer | `infrastructure` |

The use cases depend on the ports, never on the adapters. The ports land with
the use cases that need them (#15, #16); until then the application layer has
nothing to inject, and an unused `Protocol` would be an abstraction without a
use.

### Two process contracts, on purpose

There is **one bounded-capture mechanism** — `adapters/process/output.py` —
and **two owners** with different lifecycles. That is the split, not an
oversight:

| Owner | What it owns | Why it is not the other one |
|---|---|---|
| `adapters/process/runner.py` | One `handoff` command: an argv, a deadline, a report. | Runs to completion and exits. Its result is text the caller reads. |
| `adapters/browser/process.py` | The `chrome-use` session: spawn, health, shutdown, restart. | A long-lived process with a lifecycle of its own: it is started before a turn, kept across turns, and deliberately NOT killed by a turn's timeout. |

**They do NOT share the capture code**, and the document used to claim they did.
`adapters/process/output.py` is the SYNCHRONOUS mechanism (`run_bounded`,
`_Drain`, `kill_tree`) used by git, ripgrep, the shell and `handoff`.
`adapters/browser/process.py` drives an `asyncio` subprocess with its own
`_collect_output`, `_drain`, `_reap` and `_stop`, because the browser session
is awaited, not blocked on. Two implementations, deliberately, for two
concurrency models.

What follows from that, stated plainly: changing a capture limit or a cleanup
rule in `output.py` does NOT change the browser's, and a subprocess defect in
one is not automatically present in the other. Unifying them is a real option
and would be a change of its own — it is not something this tree has already
done.

What neither should become is a single "universal ProcessRunner" class: a
session that outlives the request and a command that answers one are different
contracts, and one class pretending to be both would make the browser's
shutdown path look like a command's exit.

### The page, and the two UI operations

The page is the transport, and it stays that way: `page.py` runs the scripts
and delegates. The two UI flows of #70 and #71 have their own modules and
their own scripts.

| Module | What it does | What it does not do |
|---|---|---|
| `adapters/browser/page.py` | Runs a page script, and the real browser actions (click, upload, press). | Decide what a flow means. |
| `adapters/browser/project_ui.py` | `ProjectUi`: look a project up, create it, file a conversation into it, and read the membership back. | Open a browser, or own a timer. |
| `adapters/browser/conversation_title.py` | `ConversationTitleUi`: rename the chat, and read the title back. | Open a browser, or own a timer. |
| `adapters/browser/scripts.py` | The script port, the readers of an answer, and the polling helper the flows wait with. | Know what a flow means. |
| `adapters/browser/ui_steps.py` | `UiOperation` (one operation id, one deadline, one cleanup) and `UiSteps`: the read-only probe, the single mutation step, the evidence check, the press through the browser and the read-back. | Know what a flow means, or keep a state of its own. |

The two are not merged back into `page.py`: a project and a rename have
different rules of identification and different postconditions, and one
module for both would only hide where a proof comes from. Neither UI module
opens a Chrome session of its own: both take the page's script port and the
deadline of the operation they belong to, and every step of a flow gets
what is left of it. There is one deadline system -- the helpers of
`scripts.py` (`until_read`, `step_once`, `left`) -- and no second
scheduler, clock or polling framework beside it. The scripts they walk live in
`adapters/browser/ui/`; the probes of the turn and the conversation stay in
`adapters/browser/js/`.

The two flows share the mechanism, not the rules. `ui_steps.py` holds the part
that is the same in both: the read-only probe, one mutation step, the check
of the evidence, the press of the named selector through the browser, the
read-back and the deadline. `ProjectUi` and `ConversationTitleUi` keep their
own steps, their own order and their own rules of transition -- there is no
generic UI workflow engine here, and the two modules are not merged back
into `page.py`.

Every UI operation runs inside its own context. `UiOperation` carries the
operation id, the deadline, the script port, the browser action and the
cleanup; each public operation creates one, and the context manager cleans it
up on the way out -- after a failure as well.

The state of the page belongs to the operation, not to the tab.
`window.__cguState` is a versioned namespace:
`{version, ops: {<operation id>: {seq, owners, acted, rows}}}`, and an object
that does not carry that version and that shape is not taken for the
library's state. Every popup name (`p<operation id>-<sequence>`) and every
target token (`a<operation id>-<sequence>`) carries the id of the operation
that made it, so a second run in the same tab cannot pick up the popup, the
press or the row of the first one -- and the cleanup of one operation removes
its own state and its own markers only.

#### What a step of a UI flow may answer

A step that changes the page is asked once. Its answer says which of the two
things happened:

| Answer | What it means | What the flow does |
|---|---|---|
| `{"ok": true, ...}` | the page did what was asked | the flow goes on |
| `{"ok": false, "wait": true}` | nothing was touched: the control is not on the page yet | the step is asked again |
| `{"ok": false, "act": {"selector": ...}}` | the page found the control, proved whose it is, and handed it to the browser | the browser presses it, and the step is asked again for what the page shows after that press |
| `{"ok": false, ...}` | the step failed, and may have clicked | the flow stops; the step is never asked again |

Only a read-only probe is polled. A mutating step that is asked twice would
click twice, so the retry of a mutating step is allowed only when the page
says that nothing happened.

#### What a step proves before it acts

A step that is about to change the page says what it found before it asks
for the change. The proof travels with the action, in `evidence`:

| Field | What it says |
|---|---|
| `found` | the control was on the page |
| `unique` | exactly one control matched the search |
| `owner` | the object the control belongs to: the conversation, the project, the dialog it opened |
| `why` | why the identification is trustworthy, in the page's own terms: the row it sits in, the scope it is in, the link the DOM gives |
| `selector` | the temporary selector the browser presses (`data-cgu-target`) |

The flow reads the proof and refuses the mutation without it: a target the
page did not prove is not pressed. So the page and the flow agree on what
"found" means, and a step cannot press a control it was not able to name.

The kinds say what went wrong, so that "the control is not there" and "the
control is there and cannot be pressed" are not the same failure:

| Kind | What it means |
|---|---|
| `not_found` | nothing matched: the control is not on the page (yet) |
| `ambiguous` | more than one matched: none of them may be used |
| `ownership_unproven` | a control was found, but the DOM does not say whose it is |
| `not_actionable` | the control is there, but it does not take the press |

A step that cannot name its kind says `unknown_step`: that is a bug in the
step, not a fact about the page.

The three layers keep their own part of the work: the JavaScript identifies
a control and proves whose it is, the browser adapter performs the press,
and the flow checks the postcondition afterwards. Deciding what a control
is and pressing it never happen in the same place.

There is no fallback to a more general ancestor. A control whose owner
cannot be proven is reported as `ownership_unproven`, not looked for
further up the tree. The one fallback that is left happens inside an owner
that was already proven -- the single field of a proven dialog, the single
control outside somebody else's popup -- and it says in its `why` that it
was unique, so the assumption is visible rather than silent.

The page does not press anything itself. `element.click()` dispatches an
event without the browser's hit testing, so it can act on a control that is
covered, has no size, or does not take pointer events -- a control no user
could press. So a mutating step marks the one element it chose
(`data-cgu-target`), names it in the answer, and the flow asks the browser
to press it: `chrome-use click <selector>`. The browser answers the
questions the page cannot: the size of the box, what covers it, whether it is
still moving. A browser that refuses says so, and the step fails: a press
that may have happened is never pressed a second time.

The two waits are two different functions, not one wait with a flag
(`adapters/browser/scripts.py`):

| Wait | For | What it does when the deadline is gone |
|---|---|---|
| `until_read(deadline, attempt, done)` | a read-only observation | asks once anyway, then polls; a read changes nothing, and its answer is the one the caller has to report |
| `step_once(deadline, attempt, done)` | a step that may change the page | does not start at all; the browser is not asked, and the step is never asked again after a result it cannot vouch for |

`left(deadline)` is the real remainder and never invents one: with no time left
it is `0`, and a step that needs time gets none. A read that has to answer
anyway gets `READ_TIMEOUT` — a moment of its own, so that "not proven" is an
answer and not a silent zero.

Three rules keep the answers honest, and they hold for every step of both
flows:

- **A popup is owned by the action that opened it.** The page can have several
  menus and dialogs open at once, so what a step uses is the popup that
  became visible after that step's own click, and that the DOM ties to it
  (`aria-controls`, `aria-owns`, `aria-labelledby`, nesting). A popup that
  cannot be tied to the action is not used, even when it is the only one on
  the page that holds the right text; two candidates are ambiguous, and
  neither is used.
- **Identity is proven, not assumed.** A conversation is the link whose path
  segment is exactly its id, on this site's origin, in the sidebar. A link
  that merely contains the id, or points at another site, is another
  conversation.
- **A change is read back from the object it changed.** A rename is read back
  from the conversation's own entry, or from the page heading when the page's
  own URL says it IS that conversation. A rename that cannot be seen is not a
  rename.

A rename is saved by the dialog's own control, or by a real key press through
the browser: a synthetic key event is not a key press, and a page that ignores
an untrusted event would look like it had saved the title while nothing
changed. The conversation's row is marked while its menu is open, so that a
field opened inline stays bound to that conversation.

The save control has to belong to the rename: the scope is the dialog or the
form the field is in, and the nearest div is no proof of anything. Without a
proven scope there is no save control to press, and the rename is saved by
the Enter instead. That Enter is pressed in the field the rename opened --
the page names the control, and the browser presses the key in it -- so that
the key goes where it is meant to and not wherever the focus happens to be.

## The invariants

These are the guarantees the browser flows are built to keep. They are stated
here so that a later change to the DOM or to the adapter cannot weaken one of
them quietly, and so that the tests have something concrete to assert.

The invariants are numbered, because the test plan names them: a test that
guards one of them says which one it guards. They are grouped by what they
are about -- the durable state, the title, the UI operation and the
identification.

### Persistence

| Id | Invariant | What has to be true |
|---|---|---|
| I1 | One name, one id | A name maps to exactly one conversation id, and the mapping is created once. |
| I2 | The mapping is not overwritten | A second, different id for the same name is refused, not written over the old one. |
| I3 | Concurrent processes | Two processes with one name produce one conversation and one mapping: the per-name lock is what holds them. |
| I4 | A write error is not hidden | A failed write reaches the outcome. The run fails and says that the prompt was sent, instead of warning on stderr only. Whatever the turn did -- a reply that could not be parsed, a turn that did not finish -- the failure of the write still reaches the outcome, and the error it names is the FIRST one: the write that lost the name, not the retry that failed after it. |

### Title and submission

| Id | Invariant | What has to be true |
|---|---|---|
| I5 | Truthful submission | `Submitted.no/yes/unknown` reports what really happened to the send. `no` is said only when the prompt was not sent -- a dry run, a failure before the prompt, a membership that does not hold -- and a required membership is confirmed before the prompt goes out. |
| I6 | A new conversation gets its title | A conversation that has just been given an id is titled at the latch, so a review that breaks later still leaves a named chat behind. |
| I7 | A reused conversation keeps its title | Reopening a named conversation sets the title again and reads it back; a title that is already there is not a reason to skip the check for the expected project. |
| I22 | No id, no rename | A title is set only on a conversation that has an id. Without one there is nothing to rename: the outcome keeps its own state, and no title failure is invented for a conversation that does not exist. |
| I23 | A title failure does not change the submission | The state of the prompt is the outcome's own answer. A rename that failed does not turn a sent prompt into an unsent one, and does not turn an unsent one into a sent one. |

### The UI operation

| Id | Invariant | What has to be true |
|---|---|---|
| I8 | One operation, one id, one deadline | Every UI operation gets its own operation id and works inside one deadline; every step of it gets what is left of that deadline, and no step starts after it is gone. |
| I9 | The state of an operation is not shared | The page state is a versioned namespace per operation. A second run in the same tab does not see the `acted` set, the owners or the rows of the first one, and a foreign object on `window.__cguState` is not taken for the library's state. |
| I10 | A popup belongs to the operation that opened it | A popup is used only when the DOM ties it to the trigger of this operation. A popup that merely appeared after the click, or that another operation left open, is not used. |
| I11 | A repeated workflow does not reuse an old press | The `acted` set of an earlier run never silences a step of a later one: two renames in the same tab are two renames. |
| I12 | A target selector cannot be reused | Every target token carries the operation id and a per-operation sequence number, so a selector of one operation cannot name the control of another. |
| I13 | Cleanup takes only its own | The cleanup removes its own state, its own target markers and its own popup names, and leaves the state of another operation alone. It runs after a failure as well, and a cleanup that fails does not fail the operation. The operations that are OVER may be NAMED as well -- a cleanup that did not reach the page leaves their state and their markers behind, and the next cleanup takes them back. Only the named ones are taken: an operation that may still be running keeps its state. A name is NEVER dropped: a name that is forgotten is a state the page holds for as long as the tab lives, and nobody would ever name it again. So the list of the names is not trimmed -- the RUN stops at the limit instead: it asks the page for the state of all of them at once, and a page that does not answer ends the run with a request for a fresh page. |
| I14 | Membership is three-valued | A membership is `member`, `not_member` or `unknown`. `unknown` is not `not_member`: it never moves a conversation and never reports a move that did not happen. An answer that CONTRADICTS ITSELF -- the state says one thing and the flag says another -- is an `unknown` as well: the Python side is the boundary of the trust in the page's answer, and a contradiction there is not a choice between the two. |
| I19 | An unknown is never a "no" | `not_member` is said only when the page in front of us proves the conversation is somewhere else -- another project's URL, or a breadcrumb that names another project. A link the app left behind in the sidebar proves neither membership nor its absence. |
| I20 | The three values cross the boundary | `Membership` is an enum from the page script to the caller. No boolean is squeezed out of it on the way: a caller that cannot tell "elsewhere" from "silent" would move a conversation on the strength of a page that said nothing. |
| I21 | The global navigation is not a project list | The sidebar is on every page and lists the conversations of every project, so a link in it says nothing about what the project in front of us holds. On a project's own page only the content of that page is a witness of its list. |
| I24 | The action and the evidence are about one target | The control the browser presses is the control the proof describes: the same selector, a proven owner, a reason why the identification is trustworthy, and a control on the screen. A proof of another control, a proof without an owner, a proof without visibility, or a selector of another operation is not a proof of this one -- and the browser presses nothing. The scope of this contract is stated below. |
| I25 | Nothing is pressed twice | A step that may have pressed something is not asked again; a step that reports "wait" has touched nothing and is asked again. |
| I26 | An unknown structure is a safe refusal | A structure the page does not describe is not guessed at: no container is picked by counting links, and no control is taken for another one. The step reports what it could not prove and changes nothing. |
| I27 | The project's list is the only witness on the project's page | A container the page marks as a list (`ul`, `ol`, `[role="list"]`) or names as a list of conversations, that holds the project's conversation links, is the list. A link that stands alone -- in a message, in an unrelated block, left over from an earlier render -- is not a list: it proves neither that the conversation is in the project nor that it is not. And a list the page does not SHOW -- one that lies entirely below the window, or one that a scrollport clips away -- says nothing at all: the absence of a conversation from a list nobody can see is not evidence that the project does not hold it, and the project says `unknown`. |
| I28 | A cleanup is not a change | The cleanup presses nothing, closes nothing and changes nothing the user can see: it only takes back the names THIS operation left -- its entry in the page's state, its target markers, its popup names. It is asked even when the deadline is gone, because an expired operation would otherwise keep its entry in the page's global state and its markers on the elements for as long as the tab lives. It has a budget of its own, and it is short: the cleanup of an operation may not outlive the run that asked for it. A browser that cannot answer leaves the markers where they are -- they carry the id of the operation that made them, so they are safe -- and the Python side holds no reference to them. That cleanup is BEST EFFORT, and it is not hidden: a cleanup that did not reach the page is diagnosed, and the operations that are known to be over are NAMED in the next cleanup, so the page takes their state and their markers back. The names are never dropped: a name that is dropped is a state the page holds for ever. The bound is on the state the PAGE holds and not on the list of names: when there are more names than the limit allows, the run asks the page for all of them at once, and a page that does not answer ends the run -- a fresh page is what takes the state back. An operation that may still be running is never among the names. |
| I29 | A file that exists is not a durable write | A rename that was never synced did not survive a crash, so the mapping's existence is not proof of it. A write that failed after the rename is confirmed again: the retry syncs the directory, and a disk that still refuses is reported as a failure of the run. |
| I30 | A fallback opens no budget of its own | The rename that follows a review spends what is LEFT of the caller's budget. A rename that would start after the budget is gone does not start, and the title that was asked for is reported as the failure it is. |
| I31 | A list is what the page says it is | A block of the page that happens to hold links is not a list: only a container the page marks as one (`ul`, `ol`, `[role="list"]`) or names as a COLLECTION of conversations -- by its `aria-label`, its `data-testid` OR its `id` -- that says "conversations", "conversation list", "conversation history" and the like is. A ROW is not a collection: a link, a button, a list item -- an HTML one or one the page marks with a row-like role (`listitem`, `row`, `rowgroup`, `gridcell`, `cell`, `rowheader`, `columnheader`, `treeitem`, `tab`, ...) -- whose id happens to hold those words is a row of the list, not the list. A name that is not a collection is not a list: "conversation details" is one conversation and its details, and "conversation" is a row. A message that mentions two conversations of the project, and an unrelated block that holds two links, are both not the list -- and both say `unknown`, never `not_member`. The EMPTY list is read with the same eyes as the full one: a hidden template, a link that is OFF THE SCREEN, or a link of the navigation is not a conversation the page shows, and it is not an item of the list either -- the two paths have to agree about what a conversation link is, and both of them leave such a link out. OUT OF SIGHT means out of the window the user is looking at: the page says nothing about where a link is, the layout does, and a page with no layout to ask has no out-of-sight links either. An element of NO SIZE is out of sight as well, when the page has a layout: an element the user cannot see is not a conversation the page shows. And an element the page has SCROLLED out of the box of an ancestor is clipped: the window may well hold its box, and the user still cannot read it. A scrollport of NO SIZE shows nothing of its content: there is no room in it for anything, and what is inside it is out of sight as surely as a link that is below the window. A MENTION is not an item of a list, and it does not fill one either: the path that looks for the list and the path that looks for an EMPTY list count the SAME links, so one container cannot be full for the first and empty for the second. A list of the project that shows nothing but mentions shows no conversations of the project, and the project says `not_member`. |
| I32 | A lone link is not a list | A container that says nothing about itself, and holds one link, cannot be told apart from a leftover of an earlier render. It is not a list: the project says `unknown` and nothing is moved. The same goes for an EMPTY list that the page merely MARKS (`ul`, `ol`, `[role="list"]`): a list of the page that holds nothing may be a list of something else, or a block of the page that has not filled yet, so it proves nothing about what the project holds -- the project says `unknown`, never `not_member`. An empty list the page NAMES as a collection of conversations has rendered and holds nothing: the project holds no conversations. |
| I33 | A change needs a budget the browser can take | The browser adapter raises every budget below its floor to that floor, so a change started with less than the floor would run past the deadline it was given. No change -- no step, no press, no cleanup, no Enter -- starts below the floor, and the budget of a press is measured once and handed over as it is. The budget of the Enter that sends the prompt is measured RIGHT BEFORE the press, and the reads that come before it -- the refusal text of the page -- are bounded by the same deadline: a press that is handed a budget from before those reads may land after the turn is over, and it may send a paid prompt after the caller's budget is gone. |
| I34 | A leftover is reported | A worktree that could not be removed is said out loud, on stderr, so the payload of a dry run stays exactly the payload. A clean preview is never claimed over a directory that is still on the disk. The note about it is a DIAGNOSTIC: a stderr that fails does not take the failure with it -- the failure still reaches the outcome, with the payload of the preview unchanged. |
| I35 | The receipt is bound to the message and to the identity of the turn | A new user turn is the evidence that *something* was submitted; the text of that turn is the evidence that it was *our* prompt. Only a turn that appeared AFTER the baseline counts: an old turn that holds the very same words is not the receipt of this prompt. The text of a turn is read block-aware: the page renders a message of several paragraphs as several blocks, and the break between them is part of the message. The comparison is an equality of the message read PARAGRAPH BY PARAGRAPH: the runs of whitespace INSIDE a paragraph are folded into one space (the page wraps a line its own way), but a break BETWEEN paragraphs is kept -- a prompt of one paragraph and a prompt of two are two different messages, and only the first is the receipt of the first. The comparison is not a containment either: a turn that merely contains the words is a different message. A turn that holds another message is not a receipt, a turn whose text the page does not show is not a receipt, and a page that does not name every turn it shows cannot say which turn is the receipt: the submit is `unknown`, and the prompt is not sent again to find out. |
| I36 | A waiting lock does not stop the loop | The name lock is an OS-level flock, and waiting for it is a blocking wait. The wait happens off the event loop, so a request that waits for the name does not stop the requests the same loop is serving. |
| I37 | A receipt is a correlation, and the composer is the signal | A turn that appeared and holds our prompt proves that the prompt is ON THE PAGE. It does not prove that OUR press put it there: a message typed by hand in the same tab, in the same seconds, with the same words, looks exactly the same to the page. The composer can say what the turn cannot -- a press that sent the message took it out of the composer. So the receipt is read together with the composer: a composer that STILL holds our text says that our press did nothing, the turn that appeared is somebody else's, and the submit is `unknown` -- and the prompt is not sent again to find out. What no page can settle is which key press sent the message when somebody else pressed Enter in the same window; the library says what it can prove and does not claim more. The observation has THREE values, not two: a composer that still holds OUR text, a composer the page took the text out of -- an EMPTY one -- and a composer that says nothing. The third one is not the second one: an unreadable composer -- or one that the deadline ran out before it could be read -- is NOT a cleared composer, and it is never evidence that our press did anything. And a composer that holds something ELSE is not a cleared one either: our text was CHANGED, not taken, and the observation cannot say that our press put the turn there. The submit is `unknown` then, and the prompt is not sent again. The wait between the two reads of the composer is bounded by the deadline of the turn, and a cancel during the observation is a cancel, not an observation. The receipt that comes back from a LOST TAB is a different thing, and it is not the same evidence: the recovery reopens the pinned conversation, sees that a new turn holds the prompt, and reports it. That path never sends the prompt again -- it observes and it recovers -- so it cannot duplicate a paid prompt, but it does not claim the correlation of the composer either. |
| I38 | A list belongs to the project it is said to be about | A container is the list of the project in front of us only when the page ties it to that project: it carries the IDENTITY of the project -- its `data-project-id`, `data-gizmo-id` or `data-project-name`, compared EXACTLY -- or the container itself is named after the project. The NAME of the project is the WHOLE name: the name of the project, or the name of the project followed by the words of a collection of it ("chatgpt-use conversations"). A name that merely HOLDS the name of the project is not that name: the project "Work" is not the project "Work Archive", and a container of "Work Archive" -- named "Work Archive conversations" or not named at all -- is not a container of "Work". An explicit identity of ANOTHER project is never overridden by a name that matches ours: a container that says `data-project-id="gizmo-2"` is somebody else's, whatever its name says. CONTRADICTORY identities establish nothing at all: a container that says it is ours in one attribute (`data-project-id="gizmo-1"`) and another project in another one (`data-gizmo-id="gizmo-2"`) is nobody's list, so the project says `unknown` and nothing is moved -- the other identity is the veto, whichever attribute happens to be read first. An identity can only be called somebody else's when there is something to compare it with: an id we were not given and a name we were not given cannot be compared with anything. The whole ancestry is read BEFORE anything is accepted: an identity of ANOTHER project on an ANCESTOR vetoes a container that says it is ours, exactly as an identity of another project on the container itself does. EVERY ancestor counts -- the body of the document and the document element included. A page that contradicts itself proves nothing, and the contradiction is read to the end. An ANCESTOR that carries the identity is a proof only when the page independently recognizes that ancestor as the project's own content: the ancestor is NAMED after the project as well. An ancestor that merely carries the id -- a panel the page calls something else, or one it names at all -- is not the project's content: the page never said whose content it is, and a stale link in it -- or its emptiness -- would then decide whether a conversation is moved. A collection that is not the project's own does not end the search either: a generic list nested INSIDE the project's own list is not the list of the project, and the list around it is. A collection is named the way every container is named -- by its label, its test id or its id -- and a collection named by its id is named as well. An ancestor that merely mentions the project -- an id like `archive-gizmo-1-wrapper`, a wrapper whose label holds the project's name -- is not a proof, and neither is a list that belongs to somebody else: another project's conversations, a generic `Recent conversations`, an unmarked `ul`. Such a list proves neither that the conversation is in the project nor that it is not: the project says `unknown`, and nothing is moved. |
| I39 | An incomplete snapshot cannot say "no" | The page may virtualize its history, so a snapshot that does not name every turn it shows may be missing the turn that appeared. Such a snapshot is not a proof that nothing appeared: a count that ROSE is evidence, a count that did not rise is silence, and silence is not a negative. An EMPTY snapshot is silence as well -- a page that rerenders its transcript shows nothing for a moment, and two empty sets prove nothing at all. The ladder of submissions stops on silence instead of pressing Enter again. |
| I40 | The write of the id does not stop the loop, and the name is not released before it is over | Writing the conversation id to disk is a blocking write, and it happens off the event loop. The name lock covers the whole lifecycle of the name, and the write is part of it: the lock is released only when the write has succeeded or failed for good -- a request that was cancelled waits for its write as well. The completion of the write is tracked IN THE WORKER THREAD, not in the asyncio wrapper the executor hands back: a cancelled request cancels that wrapper, and a wrapper that says "done" is not a disk that has the mapping -- the name would be released while the worker is still writing, and the next request of that name would read a mapping that is not there yet and create a second conversation. A request that is saving an id does not stop the requests the same loop is serving, and the outcome still waits for the write before it is reported: a failed write reaches the outcome. The WARNING about a failed write is a diagnostic, not a part of the write: a warning that fails -- a broken stderr -- must not keep the write from being over, or the name would be locked for good. A failed write reaches the outcome WHATEVER the turn did: a reply that could not be parsed, or a turn that did not finish, does not swallow the failure of the write, and the outcome keeps the answer that came back. The error that is reported is the FIRST one -- the write that lost the name -- and not the error of the retry that followed it. A write that WORKED is not written again: a second write that nobody asked for is a chance to fail for nothing, and a failure there would report a save that did happen as one that did not. The warning about a failed write waits for the RETRY and is said ONCE: a write that failed once and worked again is not a failure of the name, and a warning said before the retry described a state that did not last. What could not be established is the DURABILITY of the mapping: the write may have replaced the file and failed to sync the directory around it, so the failure never claims that the disk was left unchanged. | The wait for the write is UNBOUNDED, and that is deliberate: a write that never ends holds the name, and the alternative -- releasing the name while the worker is still writing -- is the race this invariant exists to prevent. A storage layer that can block for ever has to bound ITS OWN write; a timeout around the wait alone would not make the abandoned thread safe. |
| I41 | A failure the contract promises to report does not depend on the stderr | The receipt of a finished turn is the record of that turn, and a receipt that could not be written is a failure of the COMMAND -- not a line on stderr: a stderr that fails -- a closed pipe, a broken terminal -- must not take the report of the failure with it. The outcome carries it: the reply is kept, the state of the request is named, and the turn is failed. The same holds for the name of a conversation: the write that lost it reaches the outcome whatever the turn did, and the warning beside it is only a diagnostic. |
| I42 | Only the LISTING of the project answers for the project | A conversation page UNDER the project -- `/g/<project>/c/<conversation>` -- is not the listing of the project, and a collection it happens to hold says nothing about what the project holds: only the listing of the project (`/g/<project>/project`) may answer that, with the project's own list of conversations -- and only with the corroboration of I43. A page that cannot say says `unknown`, and an unknown is never a `not_member`. |
| I43 | An entry in a collection is not the current state of the collection | The listing of a project may still say that the project holds NO conversation of ours: a collection that has rendered and does not hold the conversation is the list of the project, and what the list does not hold the project does not hold. An entry that sits IN a collection is not membership on its own -- an entry of an earlier render looks exactly like a current entry, and the page has no second statement about the conversation to tell the two apart. So a collection that holds the conversation says `unknown`, and an unknown never moves a conversation. TWO renderings do not help: the page may keep ONE state and paint it twice, and the DOM cannot tell two paintings of one state from two states -- two containers that agree prove that the code counts them, not that the app has two sources (review, round twenty). The membership is claimed by the page that IS the conversation (its URL) or by the breadcrumb of the conversation's own page: those are the statements about a conversation that do not come out of a collection. An entry that puts the conversation under another project contradicts the collection it sits in -- the page says nothing then, and nothing is not a `not_member`. |
| I44 | A creation is three-valued too | The creation of a project is `created`, `not_created` or `unknown`, and the three do not collapse on the way out. `not_created` is said only when nothing was pressed that could have made a project. A create control that WAS pressed and whose result nobody saw is `unknown`: the absence of the project in the list afterwards is not a proof that it is not there -- the list may simply not have caught up. An `unknown` never authorizes a second press of the create control. And the list is read AGAIN after the right to create the name was taken: a list that has rendered and does not hold the name is evidence only while it is the CURRENT list, and a run that cannot be sure of that keeps the right it took and says `unknown`. |
| I45 | The right to create a name is CLAIMED, and the next run reconciles the claim | The entry of a name is not a note of a failure -- it is the RIGHT to create the project of that name, taken by a run whose creation was never established. It is taken BEFORE the create control is handed to the browser, and the taking is one atomic step under the lock the file uses: the check and the write happen together, so two runs that want the same name cannot both hold the right and the create control is pressed ONCE. Every claim carries a TOKEN: only the run that took the claim may give it back, and only with that token -- a claim of another run is that run's right, and a token of an earlier claim must not drop the claim that took its place. The claim is given back on every outcome that is KNOWN to be BEFORE the create control was handed to the browser -- a list that does not render after the claim, a page that cannot answer, a dialog that did not open, a run that was STOPPED: nothing was pressed, so no project can have been made, and a name that nobody created anything of is not a name that stays blocked. A cancellation is not an Exception, and a claim that a stopped run left behind is a name that nobody may ever create again. It is NOT given back because it is old, and it is NOT given back when the press MAY have happened: an unknown outcome does not become safe to repeat because time passed. When the page SHOWS the project, the claim does not go: it BECOMES the confirmed creation, with the id of the project, in ONE write. Any run may do that -- the claim it replaces may be the claim of another run, and the page settles the name for everybody. The confirmed creation is not dropped because one page showed the project: the list of another tab may still show what it showed before the creation, and a run whose list is behind must not make a second project of that name; it goes only when somebody reconciles the name on purpose -- by removing its entry from the note, which the run says out loud when it refuses. The next run reads the claim BEFORE it creates anything: it looks the project up, and if the project is there the claim is settled and the run goes on; if the list has rendered and does not show it, the run says that the creation is still unestablished and creates NOTHING -- a second project with the same name is not made on the strength of an uncertainty. The claim and the creation are read TOGETHER: a run that read them in two goes could see a world that never was. A claim that cannot be READ is not a claim that says nothing happened: an entry that is not what it claims to be -- not an object, a name that is not the name of the key, a time that is not a time, a claim with no token -- is a state this tool cannot trust, and the run says that it cannot tell and creates nothing. A time is a TIME: an entry whose time is not finite, or is a number that no calendar could hold, is a state this tool cannot trust as well. The creation that the page CONFIRMED is a second kind of entry: the project exists, and this is its id, and a name that has one may not be claimed again. The list is read AGAIN after the claim was taken: the world may have moved while the right was being taken, and the list the run read first may still show what it showed before the other run created the project. |

### Identification and action

| Id | Invariant | What has to be true |
|---|---|---|
| I15 | Exact identity, row-bound | The operation touches only the conversation and the project whose exact ids are confirmed, and a conversation's own menu control has to sit in the conversation's own row. A control of the sidebar is never used for it. |
| I16 | A unique target | Zero matches mean wait or failure, more than one means ambiguity, exactly one is the only case that may continue. A target without proven evidence is not pressed at all. |
| I17 | The press is the browser's | The page only proves which control it is; the browser presses it, with its own hit testing. A control that is not on screen -- fully transparent, or under a transparent parent -- is not offered to the browser, and a press that may have happened is never repeated. |
| I18 | One change, one read-back | A change is asked once, read back from the object it changed -- exactly the value that was asked for -- and the postcondition is the state after the action, not a state that was there before it. |

Four of them carry the weight.

**Identity and ownership are two different proofs.** Finding the right
conversation by id is not enough; the menu, the dialog and the control have to
belong to that conversation as well. Ownership is proven by the DOM -- the
control names the popup (`aria-controls`, `aria-owns`), the popup is named
after the control, or the popup sits in the control's own row. A popup that
only appeared after the click is a correlation, not a proof: without a link
the step finds nothing and waits.

**A readback has to prove a transition.** A conversation that was already in
the project before the move does not make a second reading a proof of the
move. So the move reads the state it starts from first, and a membership
that is already true ends the flow without moving anything.

**A timeout does not mean the mutation did not happen.** A browser that never
answered cannot be read as "nothing happened". The three cases are kept
apart: the action certainly did not start, it certainly happened, and it may
have happened with an unknown result — and the third case forbids the blind
retry.

**A press is the browser's, and the target is the row's.** The page proves
which control it chose; the browser decides whether that control can be
pressed at all, and a control no user could reach is not pressed. The
control also has to be the conversation's own: the menu button has to sit in
the conversation's own row, and a "More" button of the sidebar -- or of the
toolbar -- is never taken for it, even when the sidebar holds one
conversation and one button and looks like a row. When the row cannot be
proven, the step says so instead of pressing somebody else's button.

### What the target proof covers

The proof contract of I24 is the contract of the flows this change adds: the
project flows and the title flows, the ones that look for a control in the
page and press it. Every control they press is proved first -- found, unique,
on screen, owned, and with the same selector the action uses -- and nothing
is pressed without that proof.

The submission path is not part of that contract, and this change does not
make it one. It is the ported behaviour of the reference: a composer that is
checked against what was typed, a fixed send selector, and a ladder of
fallbacks. What that path guarantees is stated elsewhere: the composer is
verified before the prompt is sent (I5), the receipt is bound to the message
that was sent (I35), and the reply is read back from the page (I18).
Re-proving the
reference's own protocol here would be a second browser protocol, and this
change is not that.

### What proves a project membership

A membership is proven by one of three witnesses, and by no weaker one:

| Witness | What it says |
|---|---|
| The page's own URL | it carries both the conversation id and the project id. |
| The conversation's page | its breadcrumb shows the project: a link to it inside the breadcrumb, not in a message and not in the project list. |
| The project's page | the project list on it holds the conversation. |

A link the app left behind in the sidebar is not a witness: a stale link
survives a move that never happened. A link in the body of the chat is not a
witness either: a message may mention a project the conversation is not in.
The sidebar is not a witness at all -- it is on every page and lists the
conversations of every project, so on a project's own page it says nothing
about what that project holds; only the content of that page is a witness of
its list. And the content is a witness only when it is a LIST: a container
that holds the project's conversation links. A link that stands alone -- in a
message, in an unrelated block, left over from an earlier render -- is not a
list, and it proves neither that the conversation is in the project nor that
it is not.

The witnesses give three answers, not two. A page that shows the
conversation under the project in its own list, or a breadcrumb that names the
project, says **member**. A page that shows the conversation somewhere else
altogether says **not_member**: another project's URL, or a breadcrumb that
names another project. A page that says neither -- no breadcrumb, no
project-scoped link, nothing to read -- says **unknown**, and an unknown is
not a not_member: it does not move the conversation and it does not report a
move that did not happen. The run stops before the prompt in that case too,
and it says so in those words: a page that says nothing is not a page that
says no.
That is why the move reads the state it starts from — a conversation that
already reads as a member is not moved again, and the proof is about the
transition.

### What a named conversation may not skip

`--conversation` continues a context; it is not a way to open a URL that is
known. So a run that reuses a named conversation checks the expected project
before the prompt is sent:

- a non-empty `--project` is required, and the membership is read back from
  the page;
- a membership that does not hold ends the run with `submitted=no`, before
  the prompt and before the id is latched;
- a membership the page cannot tell ends the run the same way, and says
  that the page could not tell -- a page that says nothing is not a page
  that says no;
- the conversation is **not** moved automatically — that would be a different
  contract, and this one does not have it;
- an empty `--project` means no project is required, and nothing is checked.
## Resource ownership

Every resource has exactly one owner. The owner creates it, releases it, and
is the only layer that may kill it.

| Resource | Owner | Lifetime | Notes |
|---|---|---|---|
| The `chrome-use` process | the invocation that spawned it | one invocation | A timeout or a cancellation kills this process and nothing else — never the daemon, never Chrome, never another tab. |
| The Chrome profile and the tab | the user, not the tool | the user's session | The tool drives a tab; it never creates or destroys the profile. |
| The surface lock (`~/.chatgpt-web.lock`) | the process that holds it | the whole turn, or the server's lifetime | Held outside the state directory, because it guards the shared ChatGPT surface. Never unlinked: the OS releases it when the descriptor closes. |
| The receipts (`~/.chatgpt-use/requests/<id>.json`) | `infrastructure` | longer than the request | Written temp-file + rename, so a half-written receipt is impossible. Read by callers that may still run the Rust binary. |
| The auth store (`~/.chatgpt-use/auth.json`) | `infrastructure` | longer than the request | The MCP server's token store. |
| The update-check cache | `infrastructure` | one cache lifetime | Never on the request path. |
| The cancellation marker | the request that owns it | one request | The name carries the owner's token, so a stale marker cannot act on a later run. |
| The composition root's wiring | `cli` | the process | Plain constructor arguments; nothing else holds a reference. |

The reasoning behind the lock, the cancellation routes and the race scenarios
is in [`browser-ownership.md`](browser-ownership.md) (#6).

## The splits that are not done by line count

The Rust tree was two monoliths, and the port split them by RESPONSIBILITY
rather than module by module. Both are done; the mapping is kept as the record
of where each piece went, not as work still to do:

| Rust monolith | Where it lives now |
|---|---|
| `channel.rs` (the browser, the page probes, the conversation, the turn) | `adapters/browser` — process, page, conversation, turn |
| `tools.rs` (the catalog, the filesystem, shell, git and skills tools, the policy) | `adapters/tools` for the catalog and the tools, `adapters/git` for git, `adapters/process` for the shared capture |

The browser process adapter is `adapters/browser/process.py`: one deadline, one
cleanup path, one place where a child is stopped — and it is the ASYNC one; see
the note on the two process implementations above.

## Related

- [ADR 0001 — the runtime, the libraries, the decision](adr/0001-python-migration.md)
- [ADR 0002 — FastMCP is adopted for both MCP servers](adr/0002-fastmcp-spike.md)
- [ADR 0003 — the type checker is `ty`](adr/0003-type-checker-ty.md)
- [ADR 0004 — the retry loops stay hand-written](adr/0004-retry-loops-stay-hand-written.md)
- [ADR 0005 — the process layer stays hand-written (`sh` is not adopted)](adr/0005-sh-process-launching.md)
- [ADR 0006 — the shared process library: command identity and supervision policy](adr/0006-shared-process-library.md)
- [The migration plan](migration-plan.md) — what is built when
- [The test suite](testing.md) — what proves each layer
- [The contract](contract/) — what the behavior is
