# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.store._relational
'''
Shared relational core for the SQL store backends.

Everything that must be identical between SQLite and PostgreSQL lives here exactly once:

- the canonical DDL, parameterized by dialect (identity columns, ``BYTEA``/``BLOB``);
- **skeleton hash v1** — structural identity of an assertion made a value (see
  doc/design-persistence-architecture.md § The skeleton hash);
- ``classify_anonymous`` — the pure interp-amendment decision (equal merges / one-sided
  adopts / conflicting stays distinct / NULL-adopts-nothing under ambiguity);
- ``write_graph`` — the write-path merge algorithm over a DB-API cursor, and the
  ``onya_edge_hop`` companion-table maintenance that goes with it.

The write path is written against a synchronous DB-API cursor (``execute`` with ``?``
placeholders, ``fetchone``/``fetchall``, ``lastrowid``). SQLite drives it directly inside a
worker thread; PostgreSQL mirrors its structure asynchronously in ``onya.store.postgres``,
reusing ``skeleton_hash``, ``classify_anonymous``, and the DDL so the *semantics* are shared
even though the I/O plumbing differs. SQLite is thus the proving ground that the projection
carries no Postgres-isms.

Note on a design-doc discrepancy (flagged per the ticket): the pseudocode in
design-persistence-architecture.md § Merge on write treats "incoming interp is NULL and a
row exists" as an unconditional merge. That predates the ratified **NULL-adopts** ruling in
design-interpretations-literate.md § Merge semantics, which ``onya.graph`` implements: a
contract-free incoming assertion whose skeleton is already represented by *two or more
differing contracts* adopts neither and is dropped. Because "merge semantics are the write
semantics", ``classify_anonymous`` follows the model (the ruling), not the older pseudocode.

Second discrepancy: the architecture doc's original unique index omitted a
predicate. It must be *partial* over anonymous rows only (``WHERE ident_pk IS NULL``), else an
identified assertion and an anonymous one sharing a skeleton and interp collide — which Rule 3
explicitly permits. Corrected in ``ddl_statements``, where it is also per parent row (schema
version 2, ``onya_assertion_anon``; #101).
'''

import hashlib
from collections import namedtuple
from dataclasses import dataclass

from amara.iri import I

from onya.graph import GraphMergeError, _children, fold_prefixes, graph, is_edge, node, walk_assertions
from onya.store.base import OverlayCandidate, ShadowedConflict
from onya.terms import ONYA_INTERP, ONYA_METHOD_REL, ONYA_CONFIDENCE_REL

# Interpretation whose property values are searchable by default (alongside interp-free ones).
TEXT_INTERP = ONYA_INTERP('text')

SKELETON_HASH_VERSION = '1'
SCHEMA_VERSION = '2'

# From an older schema version to the next, run by ``ensure_schema`` once the current DDL has run (#101)
MIGRATIONS = {
    # 1 -> 2: the anonymous-row unique index is per parent row (``onya_assertion_anon``), not per graph
    '1': ['DROP INDEX IF EXISTS onya_assertion_skeleton'],
}
UPGRADE_HINT = ('An older onya made this store. Opening it once as a role that may change the schema (e.g. its '
                'owner) upgrades it; see "Upgrading a store" under 0.7.4 in onya\'s CHANGELOG.md.')

_SEP = b'\x1f'  # field separator; cannot occur in an IRI


# --- dialects -----------------------------------------------------------------------

@dataclass(frozen=True)
class Dialect:
    '''The handful of SQL spellings that differ between the two SQL backends.'''
    name: str
    identity_pk: str   # column definition for an auto-assigned BIGINT primary key
    blob_type: str     # binary column type for skeleton_hash


SQLITE = Dialect(
    name='sqlite',
    identity_pk='INTEGER PRIMARY KEY',       # rowid alias; auto-increments
    blob_type='BLOB',
)

POSTGRES = Dialect(
    name='postgres',
    identity_pk='BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY',
    blob_type='BYTEA',
)


def ddl_statements(d: Dialect) -> list[str]:
    '''The canonical schema as a list of ``CREATE`` statements for dialect ``d``.'''
    pk = d.identity_pk
    blob = d.blob_type
    return [
        'CREATE TABLE IF NOT EXISTS onya_meta ('
        ' key TEXT PRIMARY KEY,'
        ' value TEXT NOT NULL)',

        'CREATE TABLE IF NOT EXISTS onya_graph ('
        f' graph_pk {pk},'
        ' name TEXT NOT NULL UNIQUE)',

        'CREATE TABLE IF NOT EXISTS onya_ident ('
        f' ident_pk {pk},'
        ' graph_pk BIGINT NOT NULL REFERENCES onya_graph(graph_pk) ON DELETE CASCADE,'
        ' id TEXT NOT NULL,'
        ' UNIQUE (graph_pk, id))',

        # A graph's CURIE prefix map (non-canonical: it never affects identity, merge, or query
        # results; it only lets readers address labels as `schema:name`). A new table rather than
        # a schema-version bump: `CREATE TABLE IF NOT EXISTS` upgrades existing stores on open.
        'CREATE TABLE IF NOT EXISTS onya_graph_prefix ('
        ' graph_pk BIGINT NOT NULL REFERENCES onya_graph(graph_pk) ON DELETE CASCADE,'
        ' prefix TEXT NOT NULL,'
        ' namespace TEXT NOT NULL,'
        ' PRIMARY KEY (graph_pk, prefix))',

        # A graph's revision, bumped by every transaction that writes it (`VersionedStore.version`). Keyed by name
        # and left in place when the graph is dropped or replaced, so a graph made again carries on from its old
        # revision and a token is never reused.
        'CREATE TABLE IF NOT EXISTS onya_graph_rev ('
        ' name TEXT PRIMARY KEY,'
        ' rev BIGINT NOT NULL)',

        'CREATE TABLE IF NOT EXISTS onya_node ('
        f' node_pk {pk},'
        ' ident_pk BIGINT NOT NULL UNIQUE REFERENCES onya_ident(ident_pk) ON DELETE CASCADE)',

        'CREATE TABLE IF NOT EXISTS onya_node_type ('
        ' node_pk BIGINT NOT NULL REFERENCES onya_node(node_pk) ON DELETE CASCADE,'
        ' type_iri TEXT NOT NULL,'
        ' PRIMARY KEY (node_pk, type_iri))',

        'CREATE TABLE IF NOT EXISTS onya_assertion ('
        f' assertion_pk {pk},'
        ' graph_pk BIGINT NOT NULL REFERENCES onya_graph(graph_pk) ON DELETE CASCADE,'
        " kind CHAR(1) NOT NULL CHECK (kind IN ('E','P')),"
        ' origin_node BIGINT REFERENCES onya_node(node_pk) ON DELETE CASCADE,'
        ' origin_assertion BIGINT REFERENCES onya_assertion(assertion_pk) ON DELETE CASCADE,'
        ' label TEXT NOT NULL,'
        ' target_ident BIGINT REFERENCES onya_ident(ident_pk),'
        ' value TEXT,'
        ' ident_pk BIGINT UNIQUE REFERENCES onya_ident(ident_pk),'
        ' interp TEXT,'
        f' skeleton_hash {blob} NOT NULL,'
        ' CHECK ((origin_node IS NULL) <> (origin_assertion IS NULL)),'
        " CHECK ((kind = 'E' AND target_ident IS NOT NULL AND value IS NULL)"
        "     OR (kind = 'P' AND value IS NOT NULL AND target_ident IS NULL)))",

        # source/target_ident cascade too: deleting a graph cascades to onya_ident, and
        # Postgres checks this FK before the row's assertion_pk cascade clears it (SQLite
        # happens to order the cascades the other way). Cascading from every parent keeps the
        # companion table consistent regardless of which cascade path fires first.
        'CREATE TABLE IF NOT EXISTS onya_edge_hop ('
        ' assertion_pk BIGINT PRIMARY KEY REFERENCES onya_assertion(assertion_pk) ON DELETE CASCADE,'
        ' source_ident BIGINT NOT NULL REFERENCES onya_ident(ident_pk) ON DELETE CASCADE,'
        ' target_ident BIGINT NOT NULL REFERENCES onya_ident(ident_pk) ON DELETE CASCADE,'
        ' label TEXT NOT NULL)',

        'CREATE INDEX IF NOT EXISTS onya_assertion_origin_node'
        ' ON onya_assertion (graph_pk, origin_node, label)',
        'CREATE INDEX IF NOT EXISTS onya_assertion_origin_assertion'
        ' ON onya_assertion (graph_pk, origin_assertion, label)',
        'CREATE INDEX IF NOT EXISTS onya_assertion_target'
        ' ON onya_assertion (graph_pk, target_ident)',
        # Partial (anonymous-only) unique index. Rule 3 lets an identified assertion coexist
        # with an anonymous one of the same skeleton and interp, so the uniqueness backstop
        # must exclude identified rows — otherwise the two collide. Per parent row: a child's
        # skeleton doesn't include its parent's interp, so the same child under two rows that
        # differ only by interp has one skeleton (#101).
        'CREATE UNIQUE INDEX IF NOT EXISTS onya_assertion_anon'
        " ON onya_assertion (graph_pk, COALESCE(origin_assertion, 0), skeleton_hash, COALESCE(interp, ''))"
        ' WHERE ident_pk IS NULL',
        'CREATE INDEX IF NOT EXISTS onya_edge_hop_source ON onya_edge_hop (source_ident, label)',
    ]


# --- skeleton hash v1 ---------------------------------------------------------------

def skeleton_hash(kind: str, origin_key: str, label: str, target_or_value: str) -> bytes:
    '''
    SHA-256 over the canonical byte string (v1):

        edge:      "E" 0x1F origin_key 0x1F label 0x1F target_id
        property:  "P" 0x1F origin_key 0x1F label 0x1F value

    computed on model values (post-``@iri``-expansion IRIs), never on serialized forms.
    ``origin_key`` is the origin node's id (top-level), the parent assertion's explicit id
    (nested under an identified assertion), or ``hex(parent skeleton_hash)`` (nested under an
    anonymous one).
    '''
    h = hashlib.sha256()
    h.update(kind.encode('utf-8'))
    for part in (origin_key, label, target_or_value):
        h.update(_SEP)
        h.update(part.encode('utf-8'))
    return h.digest()


def hexhash(digest: bytes) -> str:
    return digest.hex()


# --- assertion traversal ------------------------------------------------------------

@dataclass
class ARecord:
    '''One assertion flattened for the write path, parents before children.'''
    obj: object            # the model assertion, used only as an identity key for parent lookup
    parent: object | None  # the parent assertion, or None for a node-origin assertion
    kind: str              # 'E' | 'P'
    label: str
    target_id: str | None  # kind == 'E'
    value: str | None      # kind == 'P'
    interp: str | None
    explicit_id: str | None
    skeleton: bytes


def iter_records(node) -> list[ARecord]:
    '''
    Flatten a node's assertions (at any depth) into ``ARecord``s with hashes, one nesting level at a time, so a parent
    comes before its children. Within a level, those carrying an ``@as`` come first (ordered by it), then the
    contract-free ones. The write path decides each assertion against those before it, so a contract-free one must
    meet every contract its skeleton gets in this write, as in ``graph.union`` (#101). Assertions sharing a
    skeleton share a parent row, hence a level.
    '''
    records: list[ARecord] = []
    # (assertion, its parent, the parent's origin key): a level at a time, not recursion, so depth is unbounded. Not
    # walk_assertions, which is depth first: the merge needs each level whole, to order it.
    level = [(a, None, str(node.id)) for a in _children(node)]
    while level:
        below = []
        for a, parent, origin_key in sorted(level, key=lambda t: (t[0].interp is None, str(t[0].interp or ''))):
            edge_ = is_edge(a)
            kind = 'E' if edge_ else 'P'
            label = str(a.label)
            if edge_:
                target_id = str(a.target.id)
                value = None
                payload = target_id
            else:
                target_id = None
                value = str(a.value)
                payload = value
            sk = skeleton_hash(kind, origin_key, label, payload)
            eid = str(a.id) if a.id is not None else None
            interp = str(a.interp) if a.interp is not None else None
            records.append(ARecord(a, parent, kind, label, target_id, value, interp, eid, sk))
            child_key = eid if eid is not None else hexhash(sk)
            below.extend((c, a, child_key) for c in _children(a))
        level = below
    return records


# --- interp-amendment decision (pure) -----------------------------------------------

def classify_anonymous(existing: list[tuple[int, str | None]], incoming_interp: str | None):
    '''
    Decide what to do with an incoming anonymous assertion given the existing rows sharing
    its skeleton (each ``(assertion_pk, interp)``; the unique index guarantees at most one
    row per distinct interp, including at most one NULL row). Returns ``(action, pk,
    set_interp)``:

    - ``('merge', pk, None)``       — fold into the row ``pk`` (interp already compatible);
    - ``('merge', pk, X)``          — fold into NULL row ``pk`` and UPDATE its interp to X
                                       (one-sided adoption);
    - ``('insert', None, None)``    — no compatible row; insert a new one;
    - ``('drop', None, None)``      — contract-free incoming, skeleton already represented by
                                       >= 2 differing contracts: adopts nothing, adds nothing.
    '''
    by_interp = {i: pk for pk, i in existing}
    if incoming_interp is not None:
        if incoming_interp in by_interp:
            return ('merge', by_interp[incoming_interp], None)
        if None in by_interp:                                   # adopt: NULL row takes the contract
            return ('merge', by_interp[None], incoming_interp)
        return ('insert', None, None)
    # incoming is contract-free
    if None in by_interp:
        return ('merge', by_interp[None], None)
    contracts = [i for i in by_interp if i is not None]
    if len(contracts) == 1:                                     # one-sided adoption of the sole contract
        return ('merge', by_interp[contracts[0]], None)
    if len(contracts) >= 2:                                     # ambiguous: NULL-adopts-nothing
        return ('drop', None, None)
    return ('insert', None, None)



# --- whole-graph write plan (pure; PostgreSQL runs it in a fixed number of round trips) --------------------

@dataclass
class PlannedRow:
    '''An assertion row to insert. ``key`` < 0 until the executor swaps in a real primary key.'''
    key: int
    rec: ARecord
    origin_node: int | None
    origin_assertion: int | None  # a real key, or another planned row's provisional key
    target_ident: int | None
    ident_pk: int | None
    edge_source: int | None       # source ident for the ``onya_edge_hop`` row (node-level edges only)
    interp: str | None


@dataclass
class WritePlan:
    rows: list[PlannedRow]             # a parent before its children, so keys can ascend
    interp_updates: dict[int, str]     # existing assertion_pk -> the interp it adopts
    deletes: list[int]                 # existing contract-free rows that two contracts displace, children and all


def plan_assertions(recs_by_node, node_pk: dict, node_ident: dict, ident: dict,
                    anon: dict, named: dict) -> WritePlan:
    '''
    Every row the write-path merge would insert or update, decided in memory: the same decisions, in the same
    order, as writing one assertion at a time (``write_graph``), each seeing the ones before it.

    recs_by_node -- ``[(node id, iter_records(node)), ...]``
    node_pk / node_ident -- node id -> its ``node_pk`` / ``ident_pk``
    ident -- id -> ``ident_pk``, for every edge target and explicit assertion id in the records
    anon -- ``(parent assertion_pk or None, skeleton)`` -> ``[(assertion_pk, interp), ...]``: the stored anonymous
        rows with those skeletons, under each parent row (None for a node's own assertions)
    named -- ``ident_pk`` -> ``(assertion_pk, skeleton, interp)``: the stored identified rows with those ids

    ``anon`` and ``named`` are updated as the plan goes. Raises ``GraphMergeError`` on a Rule 1 violation.

    A stored contract-free row that this write brings two or more contracts for is deleted, with everything under
    it, and the contracts inserted, as ``graph.union`` drops it; with one contract it adopts it.
    '''
    plan = WritePlan([], {}, [])
    # skeleton -> the anonymous records with a contract: what else a write brings for a stored contract-free row
    contracts: dict[bytes, list] = {}
    for _, recs in recs_by_node:
        for rec in recs:
            if rec.explicit_id is None and rec.interp is not None:
                contracts.setdefault(rec.skeleton, []).append(rec)
    planned: dict[int, PlannedRow] = {}  # provisional key -> its row, so a later adoption can set its interp

    def adopt(pk: int, interp: str) -> None:
        if pk < 0:
            planned[pk].interp = interp
        else:
            plan.interp_updates[pk] = interp

    def insert(rec, origin_node, origin_assertion, target_ident, ident_pk, edge_source) -> int:
        row = PlannedRow(-1 - len(plan.rows), rec, origin_node, origin_assertion, target_ident, ident_pk,
                         edge_source, rec.interp)
        plan.rows.append(row)
        planned[row.key] = row
        return row.key

    for nid, recs in recs_by_node:
        pk_by_obj: dict[int, int] = {}
        for rec in recs:
            if rec.parent is None:
                origin_node, origin_assertion, edge_source = node_pk[nid], None, node_ident[nid]
            else:
                origin_assertion = pk_by_obj.get(id(rec.parent))
                if origin_assertion is None:  # parent was dropped (NULL-adopts) -- skip its subtree
                    continue
                origin_node, edge_source = None, None  # nested edges are reified-graph structure, not base hops
            target_ident = ident[rec.target_id] if rec.kind == 'E' else None

            if rec.explicit_id is not None:  # Rule 1: matches on its ident; skeleton and interp must agree
                aipk = ident[rec.explicit_id]
                found = named.get(aipk)
                if found is None:
                    apk = insert(rec, origin_node, origin_assertion, target_ident, aipk, edge_source)
                    named[aipk] = (apk, rec.skeleton, rec.interp)
                else:
                    apk, sk_db, interp_db = found
                    if sk_db != rec.skeleton:
                        raise GraphMergeError(
                            f'Assertion id {rec.explicit_id!r} has a stored skeleton differing from the '
                            f'incoming one (Rule 1: same id implies same skeleton).')
                    if interp_db is not None and rec.interp is not None and interp_db != rec.interp:
                        raise GraphMergeError(
                            f'Assertion id {rec.explicit_id!r} carries a differing interpretation: '
                            f'{interp_db!r} vs {rec.interp!r}.')
                    if interp_db is None and rec.interp is not None:
                        adopt(apk, rec.interp)
                        named[aipk] = (apk, sk_db, rec.interp)
            else:
                existing = anon.setdefault((origin_assertion, rec.skeleton), [])
                action, apk, set_interp = classify_anonymous(existing, rec.interp)
                if action == 'drop':
                    continue
                # Same skeleton means same level, so every parent of these is decided already
                if set_interp is not None and apk >= 0 and any(
                        r.interp != rec.interp
                        and (None if r.parent is None else pk_by_obj.get(id(r.parent), False)) == origin_assertion
                        for r in contracts[rec.skeleton]):
                    plan.deletes.append(apk)
                    existing.remove((apk, None))
                    action, set_interp = 'insert', None
                if action == 'insert':
                    apk = insert(rec, origin_node, origin_assertion, target_ident, None, edge_source)
                    existing.append((apk, rec.interp))
                elif set_interp is not None:
                    adopt(apk, set_interp)
                    existing[:] = [(pk, set_interp if pk == apk else i) for pk, i in existing]
            pk_by_obj[id(rec.obj)] = apk
    return plan

# --- schema lifecycle ---------------------------------------------------------------

def ensure_schema(cur, dialect: Dialect) -> None:
    '''Create the schema if absent and record/verify the version keys. Raises
    ``UnknownSchemaVersion`` if an existing store was built by a different algorithm.'''
    from onya.store.exceptions import UnknownSchemaVersion
    for stmt in ddl_statements(dialect):
        cur.execute(stmt)
    cur.execute("SELECT value FROM onya_meta WHERE key = 'schema_version'")
    row = cur.fetchone()
    version = row[0] if row is not None else SCHEMA_VERSION
    while version in MIGRATIONS:
        for stmt in MIGRATIONS[version]:
            cur.execute(stmt)
        version = str(int(version) + 1)
        cur.execute("UPDATE onya_meta SET value = ? WHERE key = 'schema_version'", (version,))
    for key, expected in (('schema_version', SCHEMA_VERSION),
                          ('skeleton_hash_version', SKELETON_HASH_VERSION)):
        cur.execute('SELECT value FROM onya_meta WHERE key = ?', (key,))
        row = cur.fetchone()
        if row is None:
            cur.execute('INSERT INTO onya_meta (key, value) VALUES (?, ?)', (key, expected))
        elif row[0] != expected:
            raise UnknownSchemaVersion(found=row[0], expected=expected)


# --- write path (synchronous, DB-API cursor) ----------------------------------------

def bump_rev_sql(placeholder: str) -> str:
    '''The upsert that counts one more write to a graph; ``placeholder`` is the dialect's (``?`` or ``$1``).'''
    return (f'INSERT INTO onya_graph_rev (name, rev) VALUES ({placeholder}, 1)'
            ' ON CONFLICT (name) DO UPDATE SET rev = onya_graph_rev.rev + 1')


def bump_rev(cur, name: str) -> None:
    cur.execute(bump_rev_sql('?'), (str(name),))


def _get_or_create_graph(cur, name: str) -> int:
    cur.execute('SELECT graph_pk FROM onya_graph WHERE name = ?', (name,))
    row = cur.fetchone()
    if row is not None:
        return row[0]
    cur.execute('INSERT INTO onya_graph (name) VALUES (?)', (name,))
    return cur.lastrowid


def _get_or_create_ident(cur, graph_pk: int, idv: str) -> int:
    cur.execute('SELECT ident_pk FROM onya_ident WHERE graph_pk = ? AND id = ?', (graph_pk, idv))
    row = cur.fetchone()
    if row is not None:
        return row[0]
    cur.execute('INSERT INTO onya_ident (graph_pk, id) VALUES (?, ?)', (graph_pk, idv))
    return cur.lastrowid


def _get_or_create_node(cur, ident_pk: int) -> int:
    cur.execute('SELECT node_pk FROM onya_node WHERE ident_pk = ?', (ident_pk,))
    row = cur.fetchone()
    if row is not None:
        return row[0]
    cur.execute('INSERT INTO onya_node (ident_pk) VALUES (?)', (ident_pk,))
    return cur.lastrowid


def _insert_assertion(cur, graph_pk, rec: ARecord, origin_node, origin_assertion,
                      target_ident, ident_pk, interp) -> int:
    cur.execute(
        'INSERT INTO onya_assertion'
        ' (graph_pk, kind, origin_node, origin_assertion, label, target_ident, value,'
        '  ident_pk, interp, skeleton_hash)'
        ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (graph_pk, rec.kind, origin_node, origin_assertion, rec.label, target_ident,
         rec.value, ident_pk, interp, rec.skeleton),
    )
    return cur.lastrowid


def _maybe_edge_hop(cur, assertion_pk, rec: ARecord, source_ident, target_ident) -> None:
    '''Maintain the base-graph companion table for a top-level (node-origin) edge.'''
    if rec.kind != 'E' or source_ident is None:
        return
    cur.execute(
        'INSERT INTO onya_edge_hop (assertion_pk, source_ident, target_ident, label)'
        ' VALUES (?, ?, ?, ?)',
        (assertion_pk, source_ident, target_ident, rec.label),
    )


def read_prefixes(cur, graph_pk: int) -> dict[str, str]:
    '''The stored prefix map of one graph.'''
    cur.execute('SELECT prefix, namespace FROM onya_graph_prefix WHERE graph_pk = ? ORDER BY prefix',
                (graph_pk,))
    return dict(cur.fetchall())


def write_prefixes(cur, graph_pk: int, prefixes: dict | None) -> list:
    '''
    Fold ``prefixes`` into the stored map by the ``graph.add_prefixes`` rule (stored binding
    wins). Returns the ``fold_prefixes`` clashes for the caller to warn about — outside the
    worker thread, so warning filters and ``pytest.warns`` see them.
    '''
    additions, clashes = fold_prefixes(read_prefixes(cur, graph_pk), prefixes)
    for k, v in sorted(additions.items()):
        cur.execute('INSERT INTO onya_graph_prefix (graph_pk, prefix, namespace) VALUES (?, ?, ?)',
                    (graph_pk, k, v))
    return clashes


def write_graph(cur, name: str, g, *, merge: bool, dialect: Dialect = SQLITE) -> list:
    '''
    Persist ``g`` under ``name`` via the write-path merge algorithm. ``merge=True`` unions
    with the stored graph; ``merge=False`` replaces it wholesale (the relational projection
    is always normalized, so incoming duplicate occurrences collapse either way). The caller
    is responsible for the surrounding transaction and for ``g.validate_id_space()``.

    ``g.prefixes`` are folded into the stored prefix map (replaced outright under
    ``merge=False``, since the graph row is recreated). Returns prefix clashes to warn about.
    '''
    name = str(name)
    if not merge:
        cur.execute('DELETE FROM onya_graph WHERE name = ?', (name,))  # ON DELETE CASCADE
    graph_pk = _get_or_create_graph(cur, name)

    ident_cache: dict[str, int] = {}

    def ensure_ident(idv: str) -> int:
        idv = str(idv)
        pk = ident_cache.get(idv)
        if pk is None:
            pk = _get_or_create_ident(cur, graph_pk, idv)
            ident_cache[idv] = pk
        return pk

    # Node idents, node rows, node types, then every id the assertions need
    recs_by_node = [(str(nid), iter_records(n)) for nid, n in g.nodes.items()]
    node_ident = {nid: ensure_ident(nid) for nid, _ in recs_by_node}
    node_pk = {nid: _get_or_create_node(cur, ipk) for nid, ipk in node_ident.items()}
    for nid, n in g.nodes.items():
        npk = node_pk[str(nid)]
        for t in sorted(n.types, key=str):
            # Idempotent on re-put; a guarded insert keeps the DDL the only dialect divergence.
            cur.execute('SELECT 1 FROM onya_node_type WHERE node_pk = ? AND type_iri = ?', (npk, str(t)))
            if cur.fetchone() is None:
                cur.execute('INSERT INTO onya_node_type (node_pk, type_iri) VALUES (?, ?)', (npk, str(t)))
    for _, recs in recs_by_node:
        for rec in recs:
            for idv in (rec.target_id, rec.explicit_id):
                if idv is not None:
                    ensure_ident(idv)
    write_assertions(cur, graph_pk, recs_by_node, node_pk, node_ident, ident_cache)

    bump_rev(cur, name)
    return write_prefixes(cur, graph_pk, getattr(g, 'prefixes', None))


def write_assertions(cur, graph_pk, recs_by_node, node_pk: dict, node_ident: dict, ident: dict) -> None:
    '''
    Write ``recs_by_node`` (``[(node id, iter_records(node)), ...]``) under ``graph_pk`` by the write-path merge:
    read the stored rows the records could merge with, plan (``plan_assertions``), then write. ``ident`` maps every
    node id, edge target and explicit assertion id in the records to its ``ident_pk``.
    '''
    anon: dict = {}
    for sk in {r.skeleton for _, recs in recs_by_node for r in recs if r.explicit_id is None}:
        cur.execute('SELECT assertion_pk, origin_assertion, interp FROM onya_assertion'
                    ' WHERE graph_pk = ? AND skeleton_hash = ? AND ident_pk IS NULL', (graph_pk, sk))
        for apk, parent, interp in cur.fetchall():
            anon.setdefault((parent, sk), []).append((apk, interp))
    named = {}
    for ipk in {ident[r.explicit_id] for _, recs in recs_by_node for r in recs if r.explicit_id is not None}:
        cur.execute('SELECT assertion_pk, skeleton_hash, interp FROM onya_assertion WHERE ident_pk = ?', (ipk,))
        row = cur.fetchone()
        if row is not None:
            named[ipk] = (row[0], bytes(row[1]), row[2])
    plan = plan_assertions(recs_by_node, node_pk, node_ident, ident, anon, named)

    cur.executemany('DELETE FROM onya_assertion WHERE assertion_pk = ?', [(pk,) for pk in plan.deletes])
    cur.executemany('UPDATE onya_assertion SET interp = ? WHERE assertion_pk = ?',
                    [(i, pk) for pk, i in plan.interp_updates.items()])
    real: dict[int, int] = {}  # provisional key -> assigned key
    for r in plan.rows:  # a parent before its children
        apk = _insert_assertion(cur, graph_pk, r.rec, r.origin_node, real.get(r.origin_assertion, r.origin_assertion),
                                r.target_ident, r.ident_pk, r.interp)
        real[r.key] = apk
        _maybe_edge_hop(cur, apk, r.rec, r.edge_source, r.target_ident)


# --- match()/match_across() nested-property predicate --------------------------------

_WHERE_OPS = {
    '==': lambda a, b: a == b,
    '!=': lambda a, b: a != b,
    '<': lambda a, b: a < b,
    '<=': lambda a, b: a <= b,
    '>': lambda a, b: a > b,
    '>=': lambda a, b: a >= b,
}


def where_matches_values(values, where: tuple | None) -> bool:
    '''
    Does *any* of ``values`` satisfy ``where``? ``where=None`` always matches; an empty
    ``values`` never does. Compares numerically when both sides parse as a number, else as
    strings (meaningful only for ``==``/``!=``).

    ``values`` is expected to already be "every property value, at *any* nesting depth under
    the matched assertion, sharing ``where``'s label" -- not just direct children. This
    matters concretely: `@confidence` (SPEC § Optional assertion provenance) nests under
    `@method`, itself nested under the fact it corroborates, so a direct-children-only search
    would silently never find it -- exactly the shape `where=(ONYA_CONFIDENCE_REL, '>', 0.8)`
    is meant to filter on. See ``where_matches_object`` (in-memory) and each backend's
    ``_nested_prop_values`` (SQL, a recursive CTE) for how the two read paths collect this.
    '''
    if where is None:
        return True
    _label, op, want = where
    for have in values:
        try:
            have_cmp, want_cmp = float(have), float(want)
        except (TypeError, ValueError):
            have_cmp, want_cmp = str(have), str(want)
        if _WHERE_OPS[op](have_cmp, want_cmp):
            return True
    return False


def where_matches_object(assertion_obj, where: tuple | None) -> bool:
    '''
    ``where_matches_values``, collecting the candidate values itself by walking
    ``assertion_obj``'s own nested properties recursively (at any depth) for ``where``'s
    label -- the in-memory counterpart to each SQL backend's ``_nested_prop_values``, used by
    ``match_across`` (built over an already-materialized ``build_union`` graph).
    '''
    if where is None:
        return True
    label = str(where[0])
    values = [a.value for a in walk_assertions(assertion_obj) if not is_edge(a) and str(a.label) == label]
    return where_matches_values(values, where)


# --- read-time union across multiple named graphs (OverlayReadStore) ----------------

def _origin_key(origin) -> str:
    '''
    Stable grouping key for an origin (a node, or an already-reduced assertion) used by
    ``build_union`` below. Mirrors ``iter_records``'s ``origin_key``, but keyed off the
    in-memory *reduced* object rather than freshly computed each call: by the time a row's
    children are scanned (assertion_pk order guarantees parents precede children), every
    apk that reduced onto one parent object already maps to that same object, so grouping
    children by it is stable regardless of which source graph_pk they came from.
    '''
    if isinstance(origin, node):
        return str(origin.id)
    if origin.id is not None:      # an identified parent assertion
        return str(origin.id)
    return f'anon:{id(origin)}'    # an anonymous parent assertion, keyed by reduced identity


def build_union(idents, nodes, node_types, assertions) -> graph:
    '''
    Reduce pre-fetched rows from multiple graph_pks (already selected via ``WHERE graph_pk
    IN (...)``) into one graph, reproducing SPEC merge Rules 1-3 exactly as an in-memory
    ``graph.union()`` would -- not a bare concatenation of rows. Backend-agnostic: each SQL
    backend fetches its own rows (dialect-specific placeholders) via the same queries its
    existing single-graph ``_build_graph`` already uses, just scoped by ``IN (...)`` instead
    of ``= gpk``, and passes plain tuples here so the reduction logic is written once.

    Row shapes (matching each backend's existing ``_build_graph`` queries):
    - ``idents``: ``(ident_pk, id)``
    - ``nodes``: ``(node_pk, ident_pk)``
    - ``node_types``: ``(node_pk, type_iri)``
    - ``assertions``: ``(assertion_pk, kind, origin_node, origin_assertion, label,
      target_ident, value, ident_pk, interp)``, ORDERED BY assertion_pk ascending -- global
      order across the selected graph_pks still preserves each graph's own parent-before-
      child insertion order, which is all this algorithm relies on.

    Raises ``GraphMergeError`` exactly where in-memory ``graph.union()`` would: two of the
    named graphs both declaring the same explicit ``@id`` with a mismatched skeleton or a
    conflicting non-absent interpretation (Rule 1).

    Node-id-vs-assertion-id collisions across the selected graphs are not (yet) re-validated
    here -- each source graph was already validated at write time (``put`` calls
    ``g.validate_id_space()``), and a *cross-graph* collision of that kind is left as a
    known limitation of this first pass (see doc/design-persistence-architecture.md).
    '''
    g = graph()
    id_by_ipk = {ipk: idv for ipk, idv in idents}

    id_by_npk: dict[int, str] = {}
    for npk, ipk in nodes:
        nid = id_by_ipk[ipk]
        id_by_npk[npk] = nid
        if nid not in g.nodes:
            g.node(I(nid))
    for npk, type_iri in node_types:
        g[I(id_by_npk[npk])].types.add(I(type_iri))

    obj_by_apk: dict[int, object] = {}
    identified_index: dict[str, tuple] = {}   # id_str -> (obj, skeleton_key)
    anon_index: dict[tuple, dict] = {}        # (origin_key, kind, label, payload) -> {interp: obj}
    pending_edges: list[tuple] = []

    for (apk, kind, onode, oassert, label, tident, value, ident_pk_col, interp) in assertions:
        if onode is not None:
            origin = g[I(id_by_npk[onode])]
        else:
            origin = obj_by_apk.get(oassert)
            if origin is None:   # parent dropped (NULL-adopts-nothing) -- skip its subtree
                continue
        payload = value if kind == 'P' else id_by_ipk[tident]

        if ident_pk_col is not None:
            id_str = id_by_ipk[ident_pk_col]
            skeleton_key = (_origin_key(origin), kind, label, payload)
            existing = identified_index.get(id_str)
            if existing is None:
                obj = origin.add_property(I(label), value) if kind == 'P' else origin.add_edge(I(label), None)
                if kind == 'E':
                    pending_edges.append((obj, tident))
                if interp is not None:
                    obj.interp = I(interp)
                g.register_assertion_id(I(id_str), obj)
                identified_index[id_str] = (obj, skeleton_key)
            else:
                obj, existing_key = existing
                if existing_key != skeleton_key:
                    raise GraphMergeError(
                        f'Assertion id {id_str!r} has differing skeletons across the named graphs '
                        f'being unioned (Rule 1: same id implies same skeleton).'
                    )
                if obj.interp is not None and interp is not None and str(obj.interp) != interp:
                    raise GraphMergeError(
                        f'Assertion id {id_str!r} carries a differing interpretation across the '
                        f'named graphs being unioned: {obj.interp!r} vs {interp!r}.'
                    )
                if obj.interp is None and interp is not None:
                    obj.interp = I(interp)
            obj_by_apk[apk] = obj
            continue

        anon_key = (_origin_key(origin), kind, label, payload)
        bucket = anon_index.setdefault(anon_key, {})
        action, chosen, set_interp = classify_anonymous(
            [(o, i) for i, o in bucket.items()], interp)
        if action == 'drop':
            continue
        if action == 'merge':
            obj = chosen
            if set_interp is not None:   # one-sided adoption: NULL bucket takes the contract
                del bucket[None]
                bucket[set_interp] = obj
                obj.interp = I(set_interp)
        else:
            obj = origin.add_property(I(label), value) if kind == 'P' else origin.add_edge(I(label), None)
            if kind == 'E':
                pending_edges.append((obj, tident))
            if interp is not None:
                obj.interp = I(interp)
            bucket[interp] = obj
        obj_by_apk[apk] = obj

    for edge_obj, tident in pending_edges:
        tid = id_by_ipk[tident]
        if tid in g.assertion_ids:
            edge_obj.target = g.assertion_ids[tid]
        elif tid in g.nodes:
            edge_obj.target = g[tid]
        else:
            edge_obj.target = g.node(I(tid))
            edge_obj.target._stub = True  # undeclared here, as the parser leaves an undescribed target
    return g


def extract_subgraph(g: graph, root_ids: set[str], hops: int) -> graph:
    '''
    ``subgraph_across``'s extraction step, over an already-materialized union graph (see
    ``build_union``): ``graph.subgraph`` -- BFS by top-level (node-origin) edges only, matching the
    scope of the single-graph ``onya_edge_hop`` companion table, copying just that neighborhood
    into a fresh graph, with edges leaving it left as bare (dangling) nodes, exactly as the
    single-graph ``subgraph()`` behaves. (This used to be a separate implementation that treated an
    edge target that is an *identified assertion* as a bare node, and could fail on one; they now
    share the one definition.)
    '''
    return g.subgraph(root_ids, hops)


# --- overlay(): precedence-based conflict resolution across named graphs (issue #38) ---

# One assertion row, with the source graph name threaded through -- build_union's rows don't
# carry this (union never needs to know provenance to decide whether two rows merge), but
# overlay's `key()` does. Same column order as build_union's `assertions` input, with
# `graph_name` inserted right after `apk`.
_OverlayRow = namedtuple(
    '_OverlayRow', 'apk graph_name kind onode oassert label tident value ident_pk interp')


def normalize_cardinality_predicate(single_cardinality) -> callable:
    '''
    ``single_cardinality`` is polymorphic per the ticket: either a plain collection of
    assertion label IRIs, or (for arbitrary logic) a callable ``label -> bool``. Normalize
    once to the callable form. Covers assertion labels generally -- edges and properties
    share the identical cardinality ambiguity (a `primaryContact` edge is plausibly
    single-valued, `knows` plainly isn't), so this is never restricted by assertion kind.
    '''
    if callable(single_cardinality):
        return single_cardinality
    labels = {str(x) for x in single_cardinality}
    return lambda label: str(label) in labels


def make_overlay_key(*, precedence=None, prefer_confidence: bool = False):
    '''
    Build the default ``key`` function for ``overlay()`` from its convenience parameters --
    "be like Python sorting" (docs.python.org/3/howto/sorting.html): the common case is a
    plain precedence list, arbitrary logic is a caller-supplied ``key`` instead of a bespoke
    override-policy object. ``prefer_confidence=True`` makes the default key prefer a
    candidate's own `@confidence` first, falling back to `precedence` order only when
    confidence is absent or tied on both sides -- exactly `onya.provenance.highest_confidence`'s
    rule, generalized from one assertion's corroborating entries to competing whole-graph
    claims. With no `precedence` and no confidence, ties fall back to first-seen (arrival)
    order via `max`'s stable tie-breaking over dict insertion order.
    '''
    prec_index = {str(n): i for i, n in enumerate(precedence)} if precedence else {}

    def _key(c: OverlayCandidate):
        idxs = [prec_index[g] for g in c.graph_names if g in prec_index]
        prec_score = -min(idxs) if idxs else -len(prec_index)
        if not prefer_confidence:
            return (prec_score,)
        conf = c.confidence
        return (conf is not None, conf if conf is not None else 0.0, prec_score)

    return _key


def _row_confidence(apk: int, children_by_parent: dict) -> float | None:
    '''
    Best (max) confidence among `apk`'s own `@method`/`@confidence` entries, read directly
    off pre-fetched rows (the row's own subtree may not be committed into the graph yet --
    see `build_overlay`). Mirrors `onya.provenance.highest_confidence`, one layer lower.
    '''
    best = None
    for child in children_by_parent.get(apk, ()):
        if child.kind != 'E' or child.label != str(ONYA_METHOD_REL):
            continue
        for gc in children_by_parent.get(child.apk, ()):
            if gc.kind != 'P' or gc.label != str(ONYA_CONFIDENCE_REL):
                continue
            try:
                v = float(gc.value)
            except (TypeError, ValueError):
                continue
            if best is None or v > best:
                best = v
    return best


def build_overlay(idents, nodes, node_types, assertions, *, is_single, key) -> tuple:
    '''
    Like ``build_union``, but for any ``(origin, label)`` group where ``is_single(label)`` is
    true and the group's rows disagree on payload (value/target), resolve to a single winner
    via ``key`` instead of keeping every value -- ``key(candidate)`` feeds `max()`, exactly
    Python's own `sorted()`/`max(key=...)` idiom (see `make_overlay_key`).

    A genuine ``@id`` (Rule 1) conflict is ALWAYS resolved this way in overlay, regardless of
    ``is_single`` -- an explicit ``@id`` already declares single-occurrence intent by
    construction, so it never needs to be separately listed. This is overlay's one
    behavioral difference from ``union()`` for that case: never raises, always resolves.

    Returns ``(graph, list[ShadowedConflict])``. The merged view stays clean (losing
    assertions are removed, not left in the graph tagged) -- the audit trail is the returned
    list, never silently dropped.

    Documented simplification: within one cardinality-conflict group, values are grouped by
    payload alone (not ``(payload, interp)``) -- two rows sharing a payload but declaring
    different `@as` interpretations are treated as one candidate rather than two. This is a
    narrow edge case (a caller declaring differing interpretations for the identical string
    value on a single-cardinality label across two named graphs); not resolved here.

    Row shape (matching each backend's bulk fetch, `graph_name` inserted after `apk`):
    ``(assertion_pk, graph_name, kind, origin_node, origin_assertion, label, target_ident,
    value, ident_pk, interp)``, ORDERED BY assertion_pk ascending (see ``build_union``).
    '''
    rows = [_OverlayRow(*t) for t in assertions]
    g = graph()
    id_by_ipk = {ipk: idv for ipk, idv in idents}

    id_by_npk: dict[int, str] = {}
    for npk, ipk in nodes:
        nid = id_by_ipk[ipk]
        id_by_npk[npk] = nid
        if nid not in g.nodes:
            g.node(I(nid))
    for npk, type_iri in node_types:
        g[I(id_by_npk[npk])].types.add(I(type_iri))

    children_by_parent: dict[int, list] = {}
    for r in rows:
        if r.oassert is not None:
            children_by_parent.setdefault(r.oassert, []).append(r)

    obj_by_apk: dict[int, object] = {}
    anon_fine_index: dict[tuple, dict] = {}     # (origin_key, kind, label, payload) -> {interp: obj}
    coarse_groups: dict[tuple, dict] = {}        # (origin_key, kind, label) -> {payload: (obj, [rows])}
    identified_groups: dict[str, dict] = {}      # id_str -> {skeleton_key: (obj, [rows])}
    pending_edges: list[tuple] = []

    for r in rows:
        if r.onode is not None:
            origin = g[I(id_by_npk[r.onode])]
        else:
            origin = obj_by_apk.get(r.oassert)
            if origin is None:   # parent dropped (NULL-adopts-nothing) -- skip its subtree
                continue
        payload = r.value if r.kind == 'P' else id_by_ipk[r.tident]

        if r.ident_pk is not None:
            id_str = id_by_ipk[r.ident_pk]
            skeleton_key = (_origin_key(origin), r.kind, r.label, payload)
            group = identified_groups.setdefault(id_str, {})
            entry = group.get(skeleton_key)
            if entry is None:
                obj = origin.add_property(I(r.label), r.value) if r.kind == 'P' else origin.add_edge(I(r.label), None)
                if r.kind == 'E':
                    pending_edges.append((obj, r.tident))
                if r.interp is not None:
                    obj.interp = I(r.interp)
                group[skeleton_key] = (obj, [r])
            else:
                obj, contributing = entry
                contributing.append(r)
                if obj.interp is None and r.interp is not None:
                    obj.interp = I(r.interp)
            obj_by_apk[r.apk] = group[skeleton_key][0]
            continue

        origin_key = _origin_key(origin)
        fine_key = (origin_key, r.kind, r.label, payload)
        bucket = anon_fine_index.setdefault(fine_key, {})
        action, chosen, set_interp = classify_anonymous([(o, i) for i, o in bucket.items()], r.interp)
        if action == 'drop':
            continue
        if action == 'merge':
            obj = chosen
            if set_interp is not None:
                del bucket[None]
                bucket[set_interp] = obj
                obj.interp = I(set_interp)
        else:
            obj = origin.add_property(I(r.label), r.value) if r.kind == 'P' else origin.add_edge(I(r.label), None)
            if r.kind == 'E':
                pending_edges.append((obj, r.tident))
            if r.interp is not None:
                obj.interp = I(r.interp)
            bucket[r.interp] = obj
        obj_by_apk[r.apk] = obj

        coarse = coarse_groups.setdefault((origin_key, r.kind, r.label), {})
        if payload not in coarse:
            coarse[payload] = (obj, [])
        coarse[payload][1].append(r)

    conflicts: list[ShadowedConflict] = []

    def _remove(obj, kind):
        (obj.origin.remove_property if kind == 'P' else obj.origin.remove_edge)(obj)

    # --- identified (@id) conflicts: ALWAYS resolved via key(), never raise ---
    for id_str, group in identified_groups.items():
        if len(group) <= 1:
            (obj, _rows), = group.values()
            g.register_assertion_id(I(id_str), obj)
            continue
        items = [((skel[0], skel[3]), entry) for skel, entry in group.items()]  # keep origin_key/payload
        candidates = []
        for (origin_key, payload), (obj, contributing_rows) in items:
            gnames = tuple(dict.fromkeys(r.graph_name for r in contributing_rows))
            confs = [c for c in (_row_confidence(r.apk, children_by_parent) for r in contributing_rows)
                     if c is not None]
            candidates.append((OverlayCandidate(gnames, I(contributing_rows[0].label), origin_key,
                                                contributing_rows[0].kind, payload,
                                                max(confs) if confs else None), obj))
        winner_c, winner_obj = max(candidates, key=lambda pair: key(pair[0]))
        g.register_assertion_id(I(id_str), winner_obj)
        losers = [c for c, o in candidates if o is not winner_obj]
        for c, o in candidates:
            if o is not winner_obj:
                _remove(o, c.kind)
        if losers:
            conflicts.append(ShadowedConflict(
                origin=winner_c.origin, label=winner_c.label, kind=winner_c.kind,
                winner=winner_c, losers=losers,
                key_values={c.graph_names: key(c) for c, _ in candidates},
            ))

    # --- anonymous single-cardinality conflicts ---
    for (origin_key, kind, label), coarse in coarse_groups.items():
        if len(coarse) <= 1 or not is_single(I(label)):
            continue
        candidates = []
        for payload, (obj, contributing_rows) in coarse.items():
            gnames = tuple(dict.fromkeys(r.graph_name for r in contributing_rows))
            confs = [c for c in (_row_confidence(r.apk, children_by_parent) for r in contributing_rows)
                     if c is not None]
            candidates.append((OverlayCandidate(gnames, I(label), origin_key, kind, payload,
                                                max(confs) if confs else None), obj))
        winner_c, winner_obj = max(candidates, key=lambda pair: key(pair[0]))
        losers = [c for c, o in candidates if o is not winner_obj]
        for c, o in candidates:
            if o is not winner_obj:
                _remove(o, c.kind)
        conflicts.append(ShadowedConflict(
            origin=winner_c.origin, label=winner_c.label, kind=winner_c.kind,
            winner=winner_c, losers=losers,
            key_values={c.graph_names: key(c) for c, _ in candidates},
        ))

    for edge_obj, tident in pending_edges:
        tid = id_by_ipk[tident]
        if tid in g.assertion_ids:
            edge_obj.target = g.assertion_ids[tid]
        elif tid in g.nodes:
            edge_obj.target = g[tid]
        else:
            edge_obj.target = g.node(I(tid))
            edge_obj.target._stub = True  # undeclared here, as the parser leaves an undescribed target
    return g, conflicts
