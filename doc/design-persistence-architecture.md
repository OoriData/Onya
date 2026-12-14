**Design: Pluggable persistence layer for the Onya Python library**

Status: implemented as `onya.store` (files, SQLite, PostgreSQL). This began as a
pre-implementation design and keeps that voice in places; where the code has since
moved, the text below has been brought into line, and § Related layers lists what
was built on top of the store afterwards. Assumes
[SPEC.md](../SPEC.md) (especially § Assertion Identifiers and § Identity
and graph merge) and the interpretation design trio, particularly
[design-interpretations-pylib.md](design-interpretations-pylib.md) and the
merge amendment in
[design-interpretations-literate.md](design-interpretations-literate.md).
The merge rules are load-bearing throughout this document: a persistence
backend is correct exactly when a round trip through it is
indistinguishable from an in-memory graph union.

## Motivation

The Onya library today parses, builds, and serializes graphs entirely in
memory. That is the right center of gravity — the model is small and the
Literate format is the interchange story — but real use accumulates graphs
across sessions, processes, and pipelines. We need durable storage that:

- keeps the core model untouched and unaware of storage;
- starts with something trivially inspectable (files on disk) that doubles
  as the test fake;
- scales through SQLite (single-file, zero-configuration, zero added
  dependencies) to PostgreSQL (concurrent, networked, production);
- is positioned for PostgreSQL 19's native SQL/PGQ property graph queries
  without betting the design on them.

One fact discovered during research shapes the whole PostgreSQL story:
SQL/PGQ in PG 19 defines property graphs as *definitions over existing
relational tables* — a view-like schema object, no new storage engine, no
extension, no data migration. That means we do not build a "PG 17 backend"
and a separate "PG 19 backend." We build **one relational projection of
the Onya model**, served by one asyncpg driver, and the PG 19 support is a
`CREATE PROPERTY GRAPH` definition plus a query surface layered on the
same tables. The eventual deprecation of PG 17 support then deletes
nothing but a version check.

## Ground rules

- **Storage is a peripheral, not an organ.** Nothing in `onya/graph.py`,
  the parser, or the interp layer imports the store. The store imports the
  core, only. This is also the extraction seam: the whole subpackage can
  move to a supplementary distribution later (see § Packaging) as a file
  move, not a refactor.
- **The string layer round-trips absolutely.** What goes in comes out:
  property values byte-identical, `interp` and explicit `id` preserved,
  unknown interpretation IRIs untouched. No backend ever "helpfully"
  types, trims, or normalizes a value. Typed storage is a *projection*
  concern (§ Analytics projection, built as `onya.circum`), always derived, never primary.
- **Merge semantics are the write semantics.** Writing a graph into a
  store that already holds one is a graph union under SPEC merge Rules
  1–3 plus the interp compatibility amendment. A backend that cannot
  honor those rules cannot claim the merge capability.
- **Async-first, sync-tolerant.** The protocol is `async`; asyncpg
  demands it and modern callers expect it. Backends with no async I/O
  underneath (files, stdlib `sqlite3`) implement the same protocol,
  delegating to `asyncio.to_thread` where a call might block. A thin
  `onya.store.sync` wrapper (every call on one `asyncio.Runner`, so a
  loop-bound pool such as asyncpg's survives between calls) serves
  scripts and REPL use; it is a convenience, not a second protocol.
- **Capabilities over inheritance.** Backends differ in power. Rather
  than one fat interface with `NotImplementedError` landmines, we define
  a minimal base protocol plus optional capability protocols, discovered
  by `isinstance` (all are `runtime_checkable` Protocols).

## The store abstraction

### Base protocol: `GraphStore`

The floor every backend must meet: named whole graphs, checkpoint-style.

```python
# onya/store/base.py
from typing import Protocol, runtime_checkable
from collections.abc import AsyncIterator
from amara.iri import I
from onya.graph import graph

@runtime_checkable
class GraphStore(Protocol):
    async def put(self, name: I | str, g: graph, *, merge: bool = True) -> None:
        '''Persist g under name. merge=True (default) unions with any stored
        graph per SPEC merge rules; merge=False replaces wholesale.'''

    async def get(self, name: I | str) -> graph:
        '''Load the named graph, fully materialized. KeyError if absent.'''

    async def drop(self, name: I | str) -> None: ...

    def names(self) -> AsyncIterator[I | str]: ...

    async def __aenter__(self) -> 'GraphStore': ...
    async def __aexit__(self, *exc) -> None: ...
```

Graph names are IRIs, naturally aligning with `@document` in the
docheader: the common case is that a stored graph's name is its document
IRI. A store holds many named graphs; one Postgres database or SQLite
file can serve a whole application.

### Capability: `AssertionStore`

Fine-grained access without materializing the whole graph. The query
shape deliberately mirrors `graph.match()` — the existing tuple contract
`(origin, relation, target, annotations)` — so code written against the
in-memory API ports by adding `await`/`async for`.

```python
@runtime_checkable
class AssertionStore(Protocol):
    def match(self, name: I | str, origin: I | str | None = None,
              label: I | str | None = None,
              where: tuple[I | str, str, float | str] | None = None,
              *, target: I | str | None = None,
              ) -> AsyncIterator[tuple[I | str, I | str, str | I, dict]]:
        '''Stream assertions matching the given constraints, without
        loading the graph. None means unconstrained. `target` restricts
        to edges pointing at that node ("who links here?"); `where` is one
        comparison against a nested property (see § Nested-property
        predicate filtering).'''

    async def subgraph(self, name: I | str, roots: set[I | str],
                       hops: int = 1) -> graph:
        '''Materialize only the neighborhood of the given node ids —
        the working-set loader for graphs too big to get() whole.'''

    async def add(self, name, origin, label, target_or_value, *,
                  kind, interp=None, id_=None) -> None: ...
    async def remove(self, name, origin, label, target_or_value, *, kind) -> None: ...
```

File backend: not offered (it would be a lie — the file must be parsed
whole anyway). SQLite and Postgres: offered.

### Capability: `OverlayReadStore` (issue #32)

Read-only combination of multiple named graphs, without disturbing
per-graph storage — the read-time counterpart to write-time
`put(merge=True)`, for callers who deliberately keep one named graph per
source (clean per-source re-serialization, diffing, `drop()`) but want to
read a combined view across a chosen subset.

```python
@runtime_checkable
class OverlayReadStore(Protocol):
    async def union(self, names: Sequence[I | str]) -> graph:
        '''Fully materialized merged view of the named graphs, per SPEC
        Rules 1-3. GraphMergeError on a genuine Rule 1 conflict; KeyError
        if any name is absent; ValueError if names is empty.'''

    def match_across(self, names, origin=None, label=None, where=None
                     ) -> AsyncIterator[tuple]:
        '''AssertionStore.match, scoped to the union of the named graphs.'''

    async def subgraph_across(self, names, roots: set, hops: int = 1) -> graph:
        '''AssertionStore.subgraph, scoped to the union of the named graphs.'''
```

File backend: not offered (same reason as `AssertionStore` — no pushdown
is possible). The documented fallback for a backend lacking the
capability is to compose the primitives that already exist:

```python
g = await store.get(names[0])
for n in names[1:]:
    g.union(await store.get(n))
```

SQLite and Postgres: offered, via genuine `WHERE graph_pk IN (...)`
pushdown rather than `len(names)` separate round trips. The enabling
fact: `skeleton_hash` (§ The skeleton hash below) is computed from
string ids/labels/values and is **not** salted by `graph_pk` — identical
structure in two different named graphs already hashes identically. So a
bulk fetch across the selected `graph_pk`s (one query per table:
`onya_ident`, `onya_node`, `onya_node_type`, `onya_assertion`) can be
reduced into one graph by a single pass over the combined row set,
ordered by `assertion_pk` — a global ascending sort that still preserves
each source graph's own parent-before-child insertion order, which is
all the reduction needs.

The reduction itself (`onya.store._relational.build_union`) is pure
Python, shared by both SQL backends exactly the way `classify_anonymous`
already is: each backend fetches its own rows (dialect-specific
placeholders) and hands plain tuples to one shared function. It reuses
`classify_anonymous` **verbatim** for the anonymous-assertion case — the
same interp-amendment decision the write path uses, just fed
in-memory-object "primary keys" instead of database ones, since the
function's `existing` parameter is opaque about what a "pk" actually is.
Identified assertions (`@id`) are grouped by explicit id string across
the selected graphs; a skeleton or interpretation mismatch between two
graphs sharing an id raises the same `GraphMergeError` the in-memory
`graph.union()` raises for a genuine Rule 1 conflict — deliberately no
lenient mode in this pass (see § Merge-error handling below).

`match_across`/`subgraph_across` are, in this first pass, implemented by
materializing the union once (the bulk-fetch pushdown above — a small
constant number of round trips, not `len(names)`) and then filtering/
extracting in memory via the ordinary model-level `graph.match()` and a
small BFS helper (`onya.store._relational.extract_subgraph`) that mirrors
the single-graph `subgraph()`'s semantics (hops limit **node-to-node**
traversal only; a node's own nested assertion tree, however deep, is
always included in full once the node itself is in scope). This is a
deliberate, honestly-scoped simplification relative to true row-level
streaming pushdown for those two calls specifically — `union()` is where
the pushdown work concentrates, since it is the fully-materializing call
either way. A known narrower simplification in `extract_subgraph`: an
edge target that is an *identified assertion* rather than a plain node is
treated as a bare node when resolved from a union-graph copy (the
ordinary node-to-node case, by far the common one, is unaffected).

**Nested-property predicate filtering (`where=`).** Raised alongside this
work: a related, narrower need is filtering *within* one graph by a
nested property value — e.g. "edges labeled X whose nested `@confidence`
> 0.8" — without loading the whole graph. This gap already existed in
the shipped `AssertionStore.match` (only `origin`/`label`, no value
predicate); since `match_across` is new surface designed in this same
pass, the shape was fixed for both at once rather than retrofitted later
against an incompatible signature. Both `AssertionStore.match` and
`OverlayReadStore.match_across` gained an optional `where: tuple[label,
op, value]` — a single comparison against one named nested property, not
a general filter language, consistent with this store layer's stance
that `GraphQueryStore` is the escape hatch for anything richer.
`graph_table()` needs no API change for the same comparison on PG19 — a
`WHERE` clause is already the caller's own SQL. (`AssertionStore.match`
gaining this parameter is additive/backward-compatible: default `None`
means unconstrained, matching its existing wildcard convention for
`origin`/`label`.)

**Merge-error handling.** `union()` raises the same `GraphMergeError` the
in-memory path raises on a genuine Rule 1 conflict between two of the
named graphs — no lenient mode in this pass. This repo's governing
correctness law ("a backend is correct exactly when a round trip through
it is indistinguishable from an in-memory graph union") applies verbatim
once reads can merge; a silent/partial result would be a *worse*
correctness property than write-time merge already has. An
`on_conflict='raise'|'skip'` opt-in is plausible future work, not
designed here.

### `overlay()`: precedence-based conflict resolution (issue #38)

`union()` never discards data — Rule 2 corroboration always keeps every
co-existing value, and a genuine `@id` conflict raises `GraphMergeError`
rather than picking a winner. `overlay()` is `OverlayReadStore`'s more
opinionated sibling, for callers who want named graphs treated as ordered
layers: for any `(origin, label)` slot where competing values genuinely
disagree, resolve to one winner instead of keeping every value.

```python
async def overlay(
    self, names: Sequence[I | str], *,
    single_cardinality: Collection[I | str] | Callable[[I | str], bool] = frozenset(),
    key: Callable[[OverlayCandidate], object] | None = None,
    precedence: Sequence[I | str] | None = None,
    prefer_confidence: bool = False,
) -> tuple[graph, list[ShadowedConflict]]:
```

**The actual design crux was never conflict detection** — `union()` already
handles the one case that's unambiguous (`@id` mismatches, which raise).
It's **cardinality**: Onya's core model deliberately carries no
schema/cardinality constraints (SPEC § Design Principles), so nothing in
the core says whether a same-label disagreement between anonymous
assertions (e.g. two different `age` values) should shadow to one winner,
or coexist like a genuinely multi-valued property (`email`) should. A
design that shadows every disagreement would silently break the multi-valued
case; a design that shadows none just reproduces `union()`.

- **`single_cardinality`** is the caller's own declaration, since the model
  can't infer it: either a plain collection of assertion label IRIs, or a
  callable `label -> bool` for arbitrary logic (a naming convention, an
  external schema — Onya doesn't care). Since the shape layer arrived, the
  usual source is the graph's own `@cardinality` declarations:
  `onya.circum.single_valued(shapes)` returns the labels whose maximum is one,
  and passing that keeps the core schema-free while still not making every
  caller restate it. Covers edges and properties alike;
  the identical ambiguity applies to both (`primaryContact` is plausibly
  single-valued, `knows` plainly isn't). Default (empty) shadows nothing, so
  `overlay()` with no cardinality hints reduces exactly to `union()`'s
  behavior — a strict opt-in widening, never a behavior change for an
  existing caller.
- **A genuine `@id` conflict is *always* resolved via `key`, regardless of
  `single_cardinality`.** An explicit `@id` already declares
  single-occurrence intent by construction — the very reason it exists — so
  it never needs to be separately listed. This is `overlay()`'s one
  unconditional behavioral difference from `union()`: never raises on a
  Rule 1 conflict, always resolves it.
- **`key`** picks the winner among a slot's competing `OverlayCandidate`s via
  `max(candidates, key=key)` — "be like Python sorting"
  ([docs.python.org/3/howto/sorting.html](https://docs.python.org/3/howto/sorting.html)):
  arbitrary complexity is just a function, not a bespoke override-policy
  object, and it dissolves what would otherwise be a hard "global order vs.
  per-conflict-site override" API question — a caller who wants "prefer
  `xbrl_graph` for revenue but `ner_graph` for everything else" just writes
  a `key` that branches on `candidate.label`. `precedence` is sugar for the
  common case (`key=lambda c: -min(precedence.index(g) for g in
  c.graph_names)`, falling back to arrival order with no `precedence` at
  all, via `max`'s stable tie-breaking over dict insertion order).
  `prefer_confidence=True` swaps in a default key that prefers a
  candidate's own resolved `@confidence` first, falling back to
  `precedence` order only when confidence is absent or tied on both sides —
  `onya.provenance.highest_confidence`'s rule, generalized from one
  assertion's corroborating entries to competing whole-graph claims. It's a
  call flag layered on top of the same `key` mechanism, not a separate
  resolution path.
- **Losing assertions are removed from the graph, not left in it tagged.**
  The returned view stays clean — a naive reader never has to know to
  filter out shadow-marked assertions — and the audit trail is the returned
  `list[ShadowedConflict]` instead, each carrying the winner, every loser,
  and `key_values` (the computed `key()` result per candidate, keyed by
  `graph_names`, for debugging *why* something lost). Never silently
  dropped, consistent with this repo's stance (#36) of not destroying
  corroborating evidence without an explicit, separate opt-in — `overlay()`
  is just that opt-in, made explicit in its return shape.

**Implementation** (`onya.store._relational.build_overlay`, alongside
`build_union`): fetches the same bulk `WHERE graph_pk IN (...)` rows as
`union()`, with each assertion row additionally carrying its source graph
name (`build_union`'s rows never need this — merging never asks who
asserted what). Identical-value corroboration still merges via
`classify_anonymous`, unchanged; only a coarser `(origin, label)` grouping
*on top of* that reduction detects genuine disagreement, and only for
groups where `is_single(label)` holds (or, for `@id` groups, unconditionally).
A candidate's confidence is read directly off its own pre-fetched
`@method`/`@confidence` subtree (`_row_confidence`) — the losing side of a
conflict is never committed into the graph at all, so this can't reuse
`onya.provenance.highest_confidence` (which operates on already-built
graph objects) and instead mirrors its rule one layer lower, over raw rows.

**Documented simplification**: within one cardinality-conflict group,
candidate values are grouped by payload alone, not `(payload, interp)` — two
rows sharing a payload but declaring different `@as` interpretations are
treated as one candidate rather than two. A narrow edge case (a caller
declaring differing interpretations for the identical string value on a
single-cardinality label across two named graphs); not resolved here.

### Capability: `SearchStore`

Entry-point lookup without materializing a graph: "which node is the user
talking about?" It is kept apart from `AssertionStore` so that protocol stays
minimal, and so the filesystem backend (which has no `AssertionStore`) can
still offer it.

```python
@runtime_checkable
class SearchStore(Protocol):
    async def search(self, name, query, *, labels=None, types=None, limit=None,
                     min_score=0.5, per_node=True, normalize=None,
                     similarity=None) -> list: ...
    def nodes_by_type(self, name, type_iri) -> AsyncIterator[I]: ...
```

The semantics are `onya.query.search`'s (tiers exact > prefix > word >
fuzzy). SQLite and the filesystem rank in process, so they equal an in-memory
search; PostgreSQL computes the tiers in SQL and scores the fuzzy tier with
`pg_trgm` when it is installed, so fuzzy *scores* can differ. The details are
in the protocol's docstring. Offered by all three backends.

**Where `pg_trgm` lives (#90, #92).** The store looks for `pg_trgm` once, when it opens, and `has_trgm` says what it found:

- **On the connection's `search_path`** (the default install): the indexed SQL names `%`, `<%`, `similarity()` and `word_similarity()` unqualified, and the index uses `gin_trgm_ops`.
- **Installed in another schema, which the role may use** (Supabase's `extensions`, with a role whose path is just its own schema): `has_trgm` is still true, and the same SQL qualifies every `pg_trgm` name with that schema (`OPERATOR(extensions.%)`, `extensions.similarity(...)`, `extensions.gin_trgm_ops`). The schema is read from the catalog and quoted as an identifier, never taken from the caller. The index is the same index: the planner matches the operator class, not how it was spelled. Scores equal those of the unqualified form.
- **Neither** (`pg_trgm` is not installed, the role has no `USAGE` on its schema, or `onya_normalize` is missing): `has_trgm` is false and `search` ranks in process, with a log line saying which. Results are the same; only the index is missing.

The schema is read when the store opens, so after `ALTER EXTENSION pg_trgm SET SCHEMA ...` reopen the store.

### Capability: `VersionedStore` (#77)

A cache in another process (a service holding a materialized graph, a second
worker) needs to ask "has it changed?" without fetching the graph. `version(name)`
returns a **token**, a string to compare for equality and nothing else: a
different token means the graph was written, or dropped and made again, since
the last one. `KeyError` if the graph is absent, as for `get`.

```python
v = await store.version(name)
...
if await store.version(name) != v:         # one indexed read, not a fetch
    g = await store.get(name)
```

`versions(names)` gives one token for several graphs, for an overlay of authored
and runtime graphs. A name with no graph yet is allowed there: its absence is
part of the token, so the graph appearing changes it.

The relational backends keep a counter in `onya_graph_rev (name, rev)`, bumped
by the same transaction as every write (`put`, `add`, `remove`, `drop`), so a
token can never describe a state other than the one committed with it. SQLite stores add the table on open, as does PostgreSQL for a role that can create tables; a role with data privileges only, on a schema from an earlier release, must run `sql/examples/postgres-schema.sql` as the schema's owner once. It is
keyed by name and not removed with the graph, so a graph made again carries on
from its old revision and no token is reused. A graph stored before the table
existed reads as `'0'` until it is next written. The file backend returns the
file's modification time, size and inode (every write replaces the file), which
also notices a hand edit.

What it is not: a content digest (`onya.digest` is that, and needs the graph),
and it counts writes made *through the store*, so SQL run against the tables
directly is not seen. It does not push invalidation: a cache polls it. It is a
separate capability protocol, like `SearchStore`, so a backend from an entry
point is not required to offer it. All three built-in backends do.

### Capability: `GraphQueryStore` (PG 19)

```python
@runtime_checkable
class GraphQueryStore(Protocol):
    async def graph_table(self, sql: str, *args) -> list[tuple]:
        '''Execute a query containing GRAPH_TABLE(...) against this
        store's property graph definitions. Escape hatch by design:
        Onya does not wrap PGQ in its own query language.'''
```

Deliberately thin. Onya's stance (see SPEC § Design Principles) is
traversal-first at the model layer and *projection into relational space*
for anything aggregate-shaped — not the invention of a query language.
PGQ **is** relational projection with graph pattern syntax, so the right
API is to hand the user SQL, plus the curated schema documentation in
§ SQL/PGQ layer below.

### Construction

URL-dispatched factory, with backend registration via the
`onya.store.backends` entry-point group so supplementary distributions
can plug in without touching this repo:

```python
from onya.store import connect

async with await connect('file:/var/data/graphs') as store: ...
async with await connect('sqlite:app.db') as store: ...
async with await connect('postgresql://u:p@host/db') as store: ...
```

`connect` passes keyword options to the backend. For PostgreSQL they are
`asyncpg.create_pool` options, so `connect(url, max_size=3)` keeps a pool under
a session-mode pooler's connection cap (`min_size` follows `max_size` when only
that is given). When the application already has a pool, or needs one `connect`
can't build, `PostgresStore.from_pool(pool)` makes a store on it, with the same
bootstrap; the caller keeps the pool (closing the store leaves it open, unless
`owns_pool=True`). `from_pool(pool, ensure=False)` creates nothing, for a role
with data privileges on a schema someone else provisioned: it checks the core
tables and schema version (a `StoreError` names what is missing) and detects
search and SQL/PGQ support.

The Postgres backend probes `server_version` at connect time; on ≥ 19 it tries
to install the property graph definitions, and if the server accepts them the
store instance additionally satisfies `GraphQueryStore`. If it can't (no
privilege to create them, or a server that doesn't have SQL/PGQ) the store
opens without that capability rather than failing. No separate URL scheme, no
user-facing PG 17 vs 19 fork.

## Backends

| Backend | Module | Extra deps | GraphStore | AssertionStore | OverlayReadStore | SearchStore | VersionedStore | GraphQueryStore |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Literate files | `onya.store.filesystem` | none | ✓ | — | — | ✓ | ✓ | — |
| SQLite | `onya.store.sqlite` | none (stdlib) | ✓ | ✓ | ✓ | ✓ | ✓ | — |
| PostgreSQL ≥ 17 | `onya.store.postgres` | `onya[postgres]` → asyncpg | ✓ | ✓ | ✓ | ✓ | ✓ | — |
| PostgreSQL ≥ 19 with SQL/PGQ | `onya.store.postgres` | `onya[postgres]` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |

A 19 server is not enough for the last row: the server must also accept
`CREATE PROPERTY GRAPH`, and the `postgres:19rc1` image does not (§ SQL/PGQ layer). A
store opened against it simply lacks `GraphQueryStore`.

### Filesystem backend (default; the testing fake)

One Onya Literate file per named graph under a root directory:
`<root>/<slug>.onya` (with `<slug>.onya.md` accepted on read, for those
who want Markdown editor affordances; we emit `.onya`, the repo
convention). The graph name IRI is recorded in the file's own
`@docheader` `@document`, which is authoritative; the slug is a
filesystem-safe digest-suffixed rendering, never parsed back.

`put(merge=True)` is: parse existing file into a graph, union in memory
via the model's merge (the same code path every backend's semantics are
defined against), re-serialize. This backend is therefore
*definitionally correct* — it is the executable specification the SQL
backends are tested against, and the zero-dependency fake for downstream
projects' test suites. Prefixes live in the docheader: the existing file's
convention folded with the incoming graph's `prefixes` (file wins), so a
graph the store writes first comes out compact rather than explicit-IRI. Concurrency story: an OS lock
(`flock`, or `msvcrt.locking` on Windows) on a `.lock` sidecar, which the
OS drops when its holder dies, so a killed writer leaves no stale lock;
this is a testing and small-tool backend, not a contended one, and we say
so in its docstring.

### SQLite backend

Stdlib `sqlite3` under `asyncio.to_thread` — zero added dependencies, so
it is *not* extras-gated; `pip install onya` includes it. Serialized
writer (SQLite's natural mode), WAL on. Schema and write-path algorithm
are the same as Postgres (below), minus server-specific types: the schema
DDL lives once, in dialect-parameterized form, in
`onya/store/_relational.py`, and both SQL backends consume it. SQLite is
the proving ground that the relational projection has no
Postgres-isms baked into its bones.

## The relational projection (canonical schema)

This is the deferred concern from earlier design discussions, now due:
how Onya's model — recursive assertions, anonymous-by-default identity,
a shared id space for nodes and identified assertions — lands in
relational space without distortion.

### The shared identifier space gets a table

SPEC gives nodes and identified assertions one identifier space
(`AssertionIdConflict` polices it in memory). The relational projection
makes that space first-class:

```sql
CREATE TABLE onya_graph (
    graph_pk   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE            -- the graph's IRI
);

CREATE TABLE onya_ident (
    ident_pk   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    graph_pk   BIGINT NOT NULL REFERENCES onya_graph ON DELETE CASCADE,
    id         TEXT NOT NULL,                  -- IRI (or CURIE-expanded form)
    UNIQUE (graph_pk, id)
);
```

Every node id and every explicit assertion `@id` is a row here. The
`UNIQUE (graph_pk, id)` constraint *is* the shared-space rule: a
collision between a node id and an assertion id is a constraint
violation, surfaced as `AssertionIdConflict`. Edge targets reference
`onya_ident`, which resolves cleanly to *either* a node or an identified
assertion — exactly the late-binding resolution `graph.match()`
documents, with referential integrity thrown in.

```sql
CREATE TABLE onya_node (
    node_pk    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ident_pk   BIGINT NOT NULL UNIQUE REFERENCES onya_ident ON DELETE CASCADE
);

CREATE TABLE onya_node_type (
    node_pk    BIGINT NOT NULL REFERENCES onya_node ON DELETE CASCADE,
    type_iri   TEXT NOT NULL,
    PRIMARY KEY (node_pk, type_iri)
);
```

A node referenced as an edge target but never described (legal in Onya)
is simply an `onya_ident` + bare `onya_node` row — the same shape the
in-memory parser produces.

### Prefixes: kept, but outside the model

```sql
CREATE TABLE onya_graph_prefix (
    graph_pk   BIGINT NOT NULL REFERENCES onya_graph ON DELETE CASCADE,
    prefix     TEXT NOT NULL,
    namespace  TEXT NOT NULL,
    PRIMARY KEY (graph_pk, prefix)
);
```

A graph's CURIE prefix map (`graph.prefixes`) is non-canonical (SPEC §
Vocabulary prefixes): it never affects identity, merge, or query results.
It is stored so that a graph read back supports CURIE-keyed accessors,
`search` and view specs without the caller re-supplying prefixes. `put`
folds incoming prefixes by the `graph.add_prefixes` rule (the stored
binding wins; one prefix bound to a different namespace warns), and
`put(merge=False)` replaces the map. Multi-graph reads fold in `names`
order. PostgreSQL inserts with `ON CONFLICT DO NOTHING` and reads the map
back, so concurrent writers converge on one binding. The table was added
without a `schema_version` bump: `CREATE TABLE IF NOT EXISTS` upgrades an
existing store on open, and older data simply has no prefixes recorded.
Backfill from a source document by putting a prefixes-only graph,
`store.put(name, graph(prefixes=...))`, which adds prefix rows and leaves
the data untouched. `sql/examples/postgres-schema.sql` is an example-only
rendering of the full PostgreSQL DDL for teams that manage schema changes
themselves.

Opening a PostgreSQL store runs DDL only for objects that are missing
(checked with `to_regclass` against the connection's `search_path`),
because PostgreSQL checks CREATE privilege even for `IF NOT EXISTS` on an
existing object. An application role with only data privileges can
therefore open a store someone else provisioned; if core objects are
missing and it can't create them, the open fails with a `StoreError` naming
them.

### Assertions, recursively

```sql
CREATE TABLE onya_assertion (
    assertion_pk     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    graph_pk         BIGINT NOT NULL REFERENCES onya_graph ON DELETE CASCADE,
    kind             CHAR(1) NOT NULL CHECK (kind IN ('E', 'P')),
    -- exactly one origin: a node, or a parent assertion (recursion)
    origin_node      BIGINT REFERENCES onya_node,
    origin_assertion BIGINT REFERENCES onya_assertion,
    label            TEXT NOT NULL,
    target_ident     BIGINT REFERENCES onya_ident,   -- kind = 'E'
    value            TEXT,                           -- kind = 'P'
    ident_pk         BIGINT UNIQUE REFERENCES onya_ident,  -- explicit @id, if any
    interp           TEXT,                           -- interpretation IRI, if any
    skeleton_hash    BYTEA NOT NULL,
    CHECK ((origin_node IS NULL) <> (origin_assertion IS NULL)),
    CHECK ((kind = 'E' AND target_ident IS NOT NULL AND value IS NULL)
        OR (kind = 'P' AND value IS NOT NULL AND target_ident IS NULL))
);

CREATE INDEX ON onya_assertion (graph_pk, origin_node, label);
CREATE INDEX ON onya_assertion (graph_pk, origin_assertion, label);
CREATE INDEX ON onya_assertion (graph_pk, target_ident);   -- reverse traversal
CREATE UNIQUE INDEX onya_assertion_anon
    ON onya_assertion (graph_pk, COALESCE(origin_assertion, 0), skeleton_hash, COALESCE(interp, ''))
    WHERE ident_pk IS NULL;   -- anonymous rows only, per parent row; see below
```

The skeleton uniqueness index is **partial** — scoped to anonymous rows
(`ident_pk IS NULL`). Rule 3 lets an identified assertion coexist with an
anonymous one of the same skeleton *and* interp, so an unpartitioned unique
index would wrongly collide the two. Uniqueness is a concurrency backstop for
anonymous merge only; identified assertions are policed by their own
`ident_pk UNIQUE`. (Both PostgreSQL and SQLite support partial indexes.)

It is also **per parent row**. A nested assertion's skeleton includes its
parent's skeleton but not the parent's interp, so `note: x` under
`age: 28 @as number` and under `age: 28 @as text` have one skeleton. Schema
version 1 indexed `(graph_pk, skeleton_hash, interp)` and the write path
matched anonymous rows graph-wide, so the second `note` merged into the first
and the `text` row lost it. Version 2 (onya 0.7.4, #101) adds the parent, and
the write path matches an anonymous row only among its parent row's children.
Opening a version-1 store replaces the index (`MIGRATIONS` in
`onya.store._relational`), which needs a role that may change the schema.

Nested assertions are the self-reference `origin_assertion` — the
model's natural recursion, kept as adjacency rather than flattened,
because nesting depth in practice is shallow (annotation-shaped) and
fixed-depth joins cover it; a closure table is an optimization we decline
until measured need.

### The skeleton hash: structural identity, made a column

Anonymous assertions have no stored identifier; their identity *is* the
skeleton `(origin, label, target/value)`, recursively through origins.
In memory, merge compares structures. In SQL, comparing recursive
structures per-write is miserable — so we make the skeleton a value.

`skeleton_hash` is SHA-256 over a canonical UTF-8 byte string, defined
(v1) as:

```
edge:      "E" 0x1F origin_key 0x1F label 0x1F target_id
property:  "P" 0x1F origin_key 0x1F label 0x1F value
origin_key = the origin node's id                  (top-level)
           | the parent assertion's explicit id     (nested under identified)
           | hex(parent's skeleton_hash)            (nested under anonymous)
```

with all IRIs in resolved (post-`@iri`-expansion) form — hashing happens
strictly below the serialization layer, on model values. Field separator
`0x1F` cannot occur in an IRI and property values never embed raw
control characters ambiguously against it after UTF-8 encoding of the
canonical form (values are hashed as-is; only the *separator positions*
matter, and label/origin are IRI-constrained, so the parse of the
canonical string is unambiguous from the left).

Two consequences fall straight out of the SPEC merge rules:

- **Rule 2** (equal anonymous skeletons merge) becomes: same
  `skeleton_hash` ⇒ same assertion. The recursion in "origins compare
  under the merge" is handled because a nested assertion's `origin_key`
  is its parent's identity — explicit id or skeleton hash — so parents
  that merge confer identical origin keys on their children.
- **Rule 1** (same explicit id ⇒ same assertion, skeletons MUST match)
  becomes a comparison of stored vs incoming `skeleton_hash` on the
  `ident_pk` hit; mismatch raises the merge error.
- **Rule 3** (identified never merges with anonymous) is free:
  identified assertions are matched by `ident_pk`, anonymous by
  `skeleton_hash`, and the write path never crosses the streams.

Do not confuse it with `onya.digest` (a canonical *content* digest of a whole
graph, SPEC § Graph equivalence). `skeleton_hash` is a merge-identity hash: it
leaves out `@id` and interpretations on purpose, since those are what the merge
rules compare *around*. The digest includes them, because it answers "do these
graphs say the same thing", and is defined on the model, not on any store's
rows. A graph's digest is unchanged by a round trip through any backend (a
conformance test), which is the property that lets a projection record "the
graph version it was built from".

The hash is a **per-store implementation detail**, not (yet) SPEC
material: merges between independent stores happen through the model
layer, which uses real structural comparison. If we ever want wire-level
federation of stores, v1 above gets promoted to a SPEC appendix; until
then it is versioned in-schema (a `onya_meta` key) so it can be evolved
with a rebuild.

### Merge on write: the interp amendment lands in the write path

The interp merge amendment
(design-interpretations-literate.md § Merge semantics) means anonymous
merge is *not* a bare `ON CONFLICT DO NOTHING`. The amendment includes the
ratified **NULL-adopts ruling**: a contract-free (interp-absent) incoming
assertion whose skeleton is already represented by *two or more differing
contracts* can pick no side, so it adopts nothing and adds nothing — it is
dropped. The write path must reproduce the model's group semantics
(`onya.graph`), applied incrementally. Because the partial unique index
guarantees at most one anonymous row per distinct interp (including at most one
NULL row), the case analysis for an incoming anonymous assertion, within one
transaction, is:

```
rows := the anonymous rows (Rule 3) with skeleton $h under the same parent row
        (or, for a node's own assertions, with no parent row)

incoming interp is X (non-NULL):
    a row has interp X                        → merge; recurse into children
    else a row has interp NULL and this write
         brings another contract for it       → DELETE that row (and its subtree); INSERT new row
    else a row has interp NULL                → UPDATE that row SET interp = X   (one-sided adopts)
    else                                      → INSERT new row                   (conflicting stays distinct)

incoming interp is NULL:
    a row has interp NULL                     → merge; recurse into children
    else exactly one contract row present     → merge into it                    (NULL adopts the sole contract)
    else two or more differing contracts      → DROP                             (NULL-adopts-nothing ruling)
    else (no rows)                            → INSERT new NULL row
```

Each decision sees the ones made before it in the same write, so the order
matters: the write path takes an assertion's contracts (ordered by interp)
before its contract-free duplicates, a nesting level at a time, which makes the
result order-independent and idempotent, matching the batch group logic in the
model (#101). A stored contract-free row that one write brings two contracts
for is deleted, as the model drops it. Brought one write at a time, the first
contract adopts it, children and all, again as the model does. (An earlier draft of this section treated "incoming interp NULL and a row
exists" as an unconditional merge; that predated the NULL-adopts ruling and is
superseded above — "merge semantics are the write semantics.")

For identified assertions: match on `ident_pk`; skeleton mismatch or
conflicting non-absent interp is a merge error, per Rule 1 and its interp
parallel. The **partial** unique index over `(graph_pk, skeleton_hash,
COALESCE(interp, '')) WHERE ident_pk IS NULL` is the concurrency backstop for
anonymous merge under serialization anomalies, not the mechanism.

Batch shape: the driver loads graphs in topological order (nodes, then
assertions by nesting depth). `PostgresStore` reads the stored rows the
incoming skeletons and assertion ids could merge with in two queries, runs
the case analysis above in memory (`_relational.plan_assertions`, in the
same order as one-at-a-time writing), then writes one `INSERT ... SELECT
FROM unnest(...) RETURNING` per nesting depth, so a child gets its parent's
key and parents' keys stay below their children's. SQLite still writes one
assertion at a time, in process. On
PG 19, `INSERT ... ON CONFLICT DO SELECT` (new in 19) collapses the
get-or-create round trip for the common no-interp case; the driver uses
it when available, with the portable path as fallback.

## SQL/PGQ layer (PostgreSQL 19)

Because PGQ graphs are definitions over existing tables, the layer is
one migration and one capability, no storage change. Two graph
definitions, because Onya has two useful graph readings:

**The base graph** — domain traversal, nodes and node-to-node edges:

```sql
CREATE PROPERTY GRAPH onya_base
  VERTEX TABLES (
    onya_ident LABEL resource PROPERTIES (id)
  )
  EDGE TABLES (
    onya_edge_hop
      SOURCE KEY (source_ident) REFERENCES onya_ident (ident_pk)
      DESTINATION KEY (target_ident) REFERENCES onya_ident (ident_pk)
      LABEL asserted PROPERTIES (label)
  );
```

**The reified graph** — assertions as vertices, for traversing
annotation structure (provenance chains, interp audits) with the same
pattern syntax.

`onya_edge_hop` above is a thin driver-maintained companion table
(`assertion_pk, source_ident, target_ident, label`), written in the same
transaction as `onya_assertion`. Why not a view over `onya_assertion
WHERE kind = 'E'`? Because whether the initial PG 19 PGQ implementation
accepts views (or predicated subsets of tables) as vertex/edge tables is
**to be verified at implementation time against Beta docs**; the
companion table is the version that certainly works, costs one narrow
index-organized table, and can be dropped for a view if 19 final allows
it. This is the single most important thing to re-check when
implementation starts.

Usage, through the escape-hatch capability:

```python
if isinstance(store, GraphQueryStore):
    rows = await store.graph_table('''
        SELECT * FROM GRAPH_TABLE (onya_base
            MATCH (a IS resource WHERE a.id = $1)
                  -[e IS asserted WHERE e.label = $2]->(b IS resource)
                  -[f IS asserted WHERE f.label = $2]->(c IS resource)
            COLUMNS (c.id AS friend_of_friend))
    ''', str(chuks_iri), str(KNOWS))
```

**Verification status (checked against `postgres:19rc1`).** The server
reports `PostgreSQL 19rc1` and answers `CREATE PROPERTY GRAPH` with a syntax
error (psql has no `\h CREATE PROPERTY GRAPH`, and there are no
`pg_propgraph*` catalogs), so SQL/PGQ is absent from that build. That means
the major version alone does not say whether PGQ is there, and the backend
now treats a syntax error from the property graph DDL as "not available": it
logs, opens without `GraphQueryStore`, and does not fail the connection. The
PGQ test skips on such a server. The two open questions above (views as
element tables, the PGQ usage example) are therefore still unverified: they
need a build that has the feature.

Known PG 19 limitation, worn openly in our docs: no variable-length or
quantified path patterns in the initial release — fixed-depth hops only;
transitive traversals still mean recursive CTEs over `onya_edge_hop`
(for which the driver ships one canned helper, `reachable(store, name,
root, label, max_hops)`), with quantifiers expected in a later PG
release. This is another reason `GraphQueryStore` stays an escape hatch
rather than the foundation of a Onya query story.

## Analytics projection (user space)

Distinct from the canonical schema above, and the payoff of the
traversal-first stance: aggregate/analytic questions are answered by
*projecting* graph content into ordinary domain tables, then using plain
SQL — not by an aggregate-capable graph query language.

This is built, and it is **not part of `onya.store`**: it is `onya.circum`
(design: [design-circum.md](design-circum.md)). An earlier version of this
section sketched an `onya.store.project` module with a hand-written
`projection(...)` spec and a `project(store, name, spec)` call. That design
was superseded, for these reasons:

- **The spec is derived, not listed.** The shape layer
  ([design-shapes.md](design-shapes.md)) already says which properties a class
  has, their `@as`, `@cardinality` and `@range`, so `from_shapes(g, cls)` reads
  them. A hand-written `Projection` remains for exceptions.
- **It does not need a store.** It projects a graph, from wherever the graph
  came from: a file, `store.get(name)`, or a `store.union([...])` /
  `store.overlay([...])` of several named graphs. That is the right seam; a
  projection that took a store would only be able to project what that store
  could load. `materialize` can however *write into* a store's own database
  (pass the store as the target), so circumstance tables sit beside the
  `onya_*` tables in one SQLite file or PostgreSQL schema.
- **Typing comes from two places, both on the model.** A column's type is the
  shape's `@as` (a default for the label), and a value is read through its own
  `@as` when it has one, with the established laws intact: `number` is exact
  (never a float), `boolean` is strict, an unknown or absent interpretation is
  `text`, untouched, never guessed.
- **A contract failure raises, naming its node and line.** The earlier sketch
  had `on_broken_contract='null' | 'skip' | 'error'`, defaulting to `null`.
  The built projection takes the strict reading (`CircumError`, listing every
  problem, nothing written); a lenient mode can be added if the field wants
  one.

Projection stays *derived and disposable*: regenerate at will, never a
write-back path, and the graph remains the source of truth. Each run records
the graph's content digest (`onya.digest`) in the tables it wrote, so "which
graph version produced these" is answerable. Per-assertion contracts are
checked as the rows are built; shape-level guarantees about the graph itself
remain the shape layer's job, run on demand (`onya validate`), and a projection
neither imposes nor verifies them. Our "data contract layers" language should
still not lead data-engineering readers to expect more than that.

The other direction, reading circumstance tables back into a graph at read
time, is `onya.circum`'s second half (`augment` and `emit`, with resolvers and
writers; see [design-circum.md](design-circum.md) and
[design-sidecars.md](design-sidecars.md)). It reads tables; it does not make
them a storage backend, and a view it produces is never `put` in a store.

## Packaging and the extraction seam

- New subpackage `pylib/store/` (→ `onya.store` after the wheel remap),
  containing `base`, `filesystem`, `sqlite`, `_relational`, `postgres`, `sync`.
  (There is no `project` module: see § Analytics projection.)
- `pyproject.toml` gains:

  ```toml
  [project.optional-dependencies]
  postgres = ["asyncpg>=0.30"]

  [project.entry-points."onya.store.backends"]
  file = "onya.store.filesystem:FileStore"
  sqlite = "onya.store.sqlite:SqliteStore"
  postgresql = "onya.store.postgres:PostgresStore"
  ```

- `onya.store.postgres` imports asyncpg lazily inside `connect()`,
  raising `ImportError('PostgreSQL support requires: pip install
  "onya[postgres]"')`.
- On the standing question of whether relational backends belong in this
  repo at all: they stay, for now, for velocity and shared test
  infrastructure. The ground rules make later extraction mechanical:
  `onya.store.postgres` + `_relational` move to a supplementary
  distribution, registering through the same entry-point group. (`onya.circum`
  is a separate module with its own lazy asyncpg import, and doesn't move with
  them.) One caution for that day: a PEP 420 namespace-package split
  (`onya.db` as its own distribution) interacts badly with this repo's
  `pylib → onya` wheel remap (`onya/__init__.py` exists, so `onya` is a
  regular package). A sibling top-level distribution name
  (`onya-db` providing `onya_db`, or re-exporting under a documented
  alias) avoids fighting the packaging tools; decide then, not now.

## Testing strategy

One behavioral conformance suite, parameterized over every backend —
the store-layer analog of simulation-based evaluation: define the
contract once, run every implementation through it.

- Round-trip: parse fixture Literate docs (reusing
  `test/resource/`), `put`, `get`, assert model-level equality including
  `interp`, explicit ids, nested assertions, long text blocks.
- Merge matrix: Rules 1–3 and all interp amendment cases (equal /
  one-sided / conflicting / same-id conflict error), asserted identically
  against in-memory union and against `put(merge=True)` — the filesystem
  backend anchoring the chain, since its merge *is* the in-memory union.
- Id-space collisions surface as `AssertionIdConflict` from every
  backend.
- SQLite runs everywhere; Postgres suites gate on `ONYA_TEST_PG_DSN` (17)
  and `ONYA_TEST_PG19_DSN`, the latter also exercising
  `GraphQueryStore` against fixture patterns with known answers (skipped, with
  its reason, on a server that has no SQL/PGQ: see § SQL/PGQ layer).
- Digest parity: a graph's `onya.digest` is the same before and after a round
  trip through every backend.
- `onya.circum` has a SQLite suite that always runs, and a PostgreSQL one
  (`test/store/test_circum_postgres.py`, marked `integration`) on the same DSN.

Running the PostgreSQL suites locally takes a throwaway container per server
version, with no state to clean up (`--rm`):

```sh
docker run -d --rm --name onya-test-pg17 -e POSTGRES_PASSWORD=test -e POSTGRES_DB=onya_test \
    -p 127.0.0.1:54417:5432 postgres:17
docker run -d --rm --name onya-test-pg19 -e POSTGRES_PASSWORD=test -e POSTGRES_DB=onya_test \
    -p 127.0.0.1:54419:5432 postgres:19rc1
export ONYA_TEST_PG_DSN=postgresql://postgres:test@127.0.0.1:54417/onya_test
export ONYA_TEST_PG19_DSN=postgresql://postgres:test@127.0.0.1:54419/onya_test
pytest                 # the whole suite, both servers
docker stop onya-test-pg17 onya-test-pg19
```

CI runs `pytest -m "not integration"` without asyncpg installed, so the lazy
import and the skip paths are what it exercises.

## Related layers

The store is a peripheral; these were built on top of it and refer back here:

| Layer | What it adds | Touches the store how |
| --- | --- | --- |
| [Ordering](design-ordering.md) | `@ordering`, ordered accessors | Stamps are ordinary nested properties, so every backend round-trips them |
| [Digest](design-digest.md) | Canonical content digest | Parity across backends is tested; independent of `skeleton_hash` |
| [Shapes](design-shapes.md) | Declarations and `validate()` | Shapes are ordinary nodes, stored like any; `single_valued(shapes)` feeds `overlay()` |
| [Circum](design-circum.md) | KG → relational projection | Projects what `get`/`union`/`overlay` return; may write into the store's database |

## Deferred / open questions

- **Views as PGQ element tables** (flagged above): verify against PG 19
  final; drop `onya_edge_hop` for a view if permitted.
- **Skeleton hash in SPEC**: promote v1 to a SPEC appendix only if
  store-to-store federation becomes a goal.
- **Versioning / history**: out of scope. The schema does not preclude a
  later `valid_from/valid_to` treatment (PG 19's temporal `FOR PORTION
  OF` support is noted with interest), but nothing here depends on it.
- **Streaming put for very large graphs** (avoiding full in-memory graph
  before write): the `AssertionStore.add` path covers it in principle;
  a bulk streaming loader is future work.
- **True row-level streaming pushdown for `match_across`/
  `subgraph_across`**: this pass materializes the union once (bulk fetch,
  not `len(names)` round trips) and then filters/extracts in memory,
  rather than pushing the reduction itself into SQL row-by-row. Revisit
  if profiling on a real workload shows the materialization step
  dominates for graphs too large to build in memory per call.
