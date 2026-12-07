# How the golden files are maintained

The contract files are maintained by hand, and the suite is what holds them to
the code: a change to the public surface has to be a deliberate change to the
file. That property only survives if the files contain **no incidental
values**, so this note says which fields are normalized, which must match
exactly, and how a change is reviewed.

## The rule that matters most

**The contract files are maintained here, never generated from the
implementation under test.**
A fixture regenerated from the implementation under test can only ever agree
with it. The tests read `contract.json` as an input; they do not write it. The
crate that used to generate these files is gone, and what keeps them tied to
the code now is the suite: `tests/python/test_contract_coverage.py` holds the
map of what decides what, and `mise run check` fails on the part of the
surface nobody updated.

## This contract is not a captured transcript

Most of it is **not** a recording of a run. It is a hand-maintained document
with fixed inputs baked in (`"the answer"`, `"example"`, a `busy` error), so
there is nothing to normalize: nothing variable is ever produced. It used to be
built by the crate calling the same functions the commands call; that
generator went with the Rust tree, and the Python tests in
`tests/python/test_contract_coverage.py` are what keep the document tied to the
code now (see the *Maintaining the contract files* section of
[`BASELINE.md`](BASELINE.md)).

| Section | Normalized? | Why |
|---|---|---|
| `cli` | no | the CLI's own metadata; deterministic. |
| `errors`, `exit_codes` | no | constant tables. |
| `envelopes` | yes, at the source | Ids, timestamps and message text are fixed literals (`pr-42`, `1700000000`, `the answer`). |
| `receipts` | yes, at the source | The sample receipt sets `created_at`, `updated_at` and `pid` to `0`. |
| `delegation` | yes, at the source | One fixed goal string and one fixed step. |
| `tools` | no | The catalog and the policy lists are constants. |
| `mcp`, `serve`, `oauth` | mostly | `client_id` is the pattern string `cgu-client-<8 hex>`, the token is `<opaque>`, `expires_in` is the fixed lifetime. `msg_…0001` and `call_1` are fixtures, not generated values. |
| `paths`, `environment` | no | Constants, with `~` written literally. |
| `help.txt` | no | the CLI's rendering; informative only. |

So the maintenance burden is small on purpose. The one thing that must never
happen is letting a *generated* value into a section that is otherwise fixed —
that turns a reviewable diff into a diff that changes on every run.

## Fields that must match exactly

Everything in `contract.json` and `failure-corpus.json` is compared as parsed
JSON (not by whitespace), on every test run. The comparison is on the whole
value, so a changed default, a renamed flag, a new status or a dropped error
kind all fail the same way.

`help.txt` is a snapshot of the CLI's own `--help` rendering, and it is
**informative, not normative**: a deliberate help-wording change rewrites it,
and the port may word its own help differently.

## Which fields are allowed to vary

None, inside the normative files. Three things live *outside* them:

- **Timestamps, pids and generated ids** in a *live* receipt are variable by
  nature; the contract describes their *shape* and their *lifecycle*, not their
  values.
- **The corpus case text** comes from `docs/failure-semantics-corpus.md`. Change
  the prose there and the JSON beside it; the test that compares the two fails
  if only one of them moved.
- **`help.txt`** changes whenever the CLI framework's rendering changes, which
  an upgrade of it can do without any change to the surface.

## Reviewing a fixture update

1. Change the code.
2. Run `mise run check` — it fails, naming the part of the contract that
   moved.
3. Update the contract file and the prose that describes it.
4. **Read the diff.** The diff is the review. If it shows a change you did not
   mean to make, the test did its job.
5. If the change alters what a caller sees, say so in the pull request and list
   it under *Deviations* in [`BASELINE.md`](BASELINE.md) with a disposition.
6. If it is a contract change the Python port has to honor, reference it from
   the implementation issue in [`../MIGRATION.md`](../MIGRATION.md).

## Documenting an intentional contract change

Every entry whose behavior changes gets:

- the **disposition** (`preserve` / `intentional_change` / `bug` /
  `deprecated` / `undocumented`, per [`BASELINE.md`](BASELINE.md));
- the **before** value and the **after** value;
- **why**, in one sentence, linking the issue that decided it.

A change with no disposition is treated as `preserve` and will be ported as-is.
That default is deliberate: silence must not become an accidental approval.

## Related

- [`BASELINE.md`](BASELINE.md) — the pinned tree and the disposition vocabulary.
- [`README.md`](README.md) — what each file is and how it is checked.
