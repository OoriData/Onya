# SPDX-FileCopyrightText: 2023-present Oori Data <info@oori.dev>
# SPDX-License-Identifier: Apache-2.0
# onya.store.sqlite
'''
SQLite store backend — stdlib ``sqlite3``, zero added dependencies (not extras-gated;
``pip install onya`` includes it).

Concurrency posture: a single writer connection, serialized. The connection is opened with
``check_same_thread=False`` and every access is guarded by an ``asyncio.Lock`` and runs
through ``asyncio.to_thread`` — so it is used from at most one thread at a time and never
blocks the event loop. ``PRAGMA journal_mode=WAL`` and ``PRAGMA foreign_keys=ON`` are set at
open. This is a solid single-process backend; for networked, multi-writer concurrency use
PostgreSQL.

Implements ``GraphStore``, ``AssertionStore``, ``OverlayReadStore``, and ``SearchStore`` (ranked
in-process with ``onya.query``'s scorer over SQL-filtered candidate rows — not indexed). The
schema, skeleton hashing, and write-path merge algorithm are shared with PostgreSQL in ``onya.store._relational``.
'''

import asyncio
import sqlite3

from amara.iri import I

from onya.graph import edge, graph, warn_prefix_clashes
from onya.query import DEFAULT_MIN_SCORE, normalize as query_normalize, rank, score_candidates
from onya.store import _relational as rel
from onya.store.base import combined_version, refuse_transient
from onya.store._relational import Dialect, SQLITE

_BATCH = 512  # fetchmany batch size for streaming match()


def _url_to_path(url: str) -> str:
    raw = url.partition(':')[2]
    if raw == ':memory:' or raw == '':
        return ':memory:'
    if raw.startswith('//'):   # sqlite:///abs.db -> /abs.db ; sqlite://rel -> rel
        raw = raw[2:]
    return raw or ':memory:'


class SqliteStore:
    '''A SQLite database holding many named graphs. Satisfies ``GraphStore`` + ``AssertionStore``
    + ``OverlayReadStore`` + ``SearchStore``.'''

    dialect: Dialect = SQLITE

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._lock = asyncio.Lock()

    # --- construction / lifecycle ---------------------------------------------------

    @classmethod
    async def from_url(cls, url: str) -> SqliteStore:
        path = _url_to_path(url)

        def _open() -> sqlite3.Connection:
            conn = sqlite3.connect(path, check_same_thread=False)
            try:
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('PRAGMA foreign_keys=ON')
                cur = conn.cursor()
                rel.ensure_schema(cur, cls.dialect)
                conn.commit()
            except BaseException:  # e.g. UnknownSchemaVersion: don't leave the file open (and locked) behind us
                conn.close()
                raise
            return conn

        conn = await asyncio.to_thread(_open)
        return cls(conn)

    async def __aenter__(self) -> SqliteStore:
        return self

    async def __aexit__(self, *exc) -> None:
        await asyncio.to_thread(self._conn.close)

    async def _run(self, fn, *args):
        '''Serialize access to the single connection and run ``fn(conn, *args)`` off-loop.'''
        async with self._lock:
            return await asyncio.to_thread(fn, self._conn, *args)

    # --- GraphStore -----------------------------------------------------------------

    async def put(self, name: I | str, g: graph, *, merge: bool = True) -> None:
        g.validate_id_space()  # node-id vs assertion-id collision -> AssertionIdConflict
        refuse_transient(g)

        def _put(conn):
            cur = conn.cursor()
            try:
                clashes = rel.write_graph(cur, str(name), g, merge=merge, dialect=self.dialect)
                conn.commit()
                return clashes
            except Exception:
                conn.rollback()
                raise

        warn_prefix_clashes(await self._run(_put), stacklevel=2)

    async def get(self, name: I | str) -> graph:
        def _get(conn):
            cur = conn.cursor()
            gpk = _graph_pk(cur, str(name))
            if gpk is None:
                raise KeyError(str(name))
            return _build_graph(cur, gpk)

        return await self._run(_get)

    async def drop(self, name: I | str) -> None:
        def _drop(conn):
            cur = conn.cursor()
            gpk = _graph_pk(cur, str(name))
            if gpk is None:
                raise KeyError(str(name))
            cur.execute('DELETE FROM onya_graph WHERE graph_pk = ?', (gpk,))
            rel.bump_rev(cur, str(name))  # the revision outlives the graph: a graph made again carries on from it
            conn.commit()

        await self._run(_drop)

    # --- VersionedStore -------------------------------------------------------------

    async def version(self, name: I | str) -> str:
        def _version(conn):
            row = conn.execute('SELECT r.rev FROM onya_graph g LEFT JOIN onya_graph_rev r ON r.name = g.name'
                               ' WHERE g.name = ?', (str(name),)).fetchone()
            if row is None:
                raise KeyError(str(name))
            return str(row[0] or 0)  # a graph stored before revisions were kept reads as 0 until it is written

        return await self._run(_version)

    async def versions(self, names) -> str:
        return await combined_version(self, names)

    async def names(self):
        def _names(conn):
            return [r[0] for r in conn.execute('SELECT name FROM onya_graph ORDER BY name')]

        for name in await self._run(_names):
            yield I(name)

    # --- AssertionStore -------------------------------------------------------------

    async def match(self, name: I | str, origin: I | str | None = None,
                    label: I | str | None = None, where=None, *, target: I | str | None = None):
        rows = await self._run(_match_blocking, str(name),
                               None if origin is None else str(origin),
                               None if label is None else str(label), where,
                               None if target is None else str(target))
        for r in rows:
            yield r

    async def subgraph(self, name: I | str, roots: set[I | str], hops: int = 1) -> graph:
        root_ids = {str(r) for r in roots}
        return await self._run(_subgraph_blocking, str(name), root_ids, int(hops))

    # --- OverlayReadStore -------------------------------------------------------------

    async def union(self, names) -> graph:
        gpks = await self._run(_resolve_graph_pks, [str(n) for n in names])
        g = await self._run(_union_blocking, gpks)
        return await self._with_prefixes(g, gpks)

    async def _with_prefixes(self, g: graph, gpks: list[int]) -> graph:
        '''Attach the named graphs' stored prefixes, folded in `names` order (first wins, warns
        on a clash, as chaining `graph.union()` would). Folded here, on the caller's thread.'''
        def _read(conn):
            cur = conn.cursor()
            return [rel.read_prefixes(cur, gpk) for gpk in gpks]
        for pmap in await self._run(_read):
            g.add_prefixes(pmap)
        return g

    async def match_across(self, names, origin: I | str | None = None,
                           label: I | str | None = None, where=None):
        gpks = await self._run(_resolve_graph_pks, [str(n) for n in names])
        rows = await self._run(_match_across_blocking, gpks,
                               None if origin is None else str(origin),
                               None if label is None else str(label), where)
        for r in rows:
            yield r

    async def subgraph_across(self, names, roots: set[I | str], hops: int = 1) -> graph:
        gpks = await self._run(_resolve_graph_pks, [str(n) for n in names])
        root_ids = {str(r) for r in roots}
        g = await self._run(_subgraph_across_blocking, gpks, root_ids, int(hops))
        return await self._with_prefixes(g, gpks)

    async def overlay(self, names, *, single_cardinality=frozenset(), key=None,
                      precedence=None, prefer_confidence: bool = False):
        str_names = [str(n) for n in names]
        gpks = await self._run(_resolve_graph_pks, str_names)
        gpk_to_name = dict(zip(gpks, str_names, strict=True))
        is_single = rel.normalize_cardinality_predicate(single_cardinality)
        resolved_key = key if key is not None else rel.make_overlay_key(
            precedence=[str(p) for p in precedence] if precedence is not None else None,
            prefer_confidence=prefer_confidence)
        g, conflicts = await self._run(_overlay_blocking, gpk_to_name, is_single, resolved_key)
        return await self._with_prefixes(g, gpks), conflicts

    async def add(self, name: I | str, origin: I | str, label: I | str, target_or_value,
                  *, kind: str, interp: I | str | None = None, id_: I | str | None = None) -> None:
        def _add(conn):
            cur = conn.cursor()
            try:
                _add_blocking(cur, str(name), str(origin), str(label), target_or_value,
                              kind=kind, interp=None if interp is None else str(interp),
                              id_=None if id_ is None else str(id_))
                rel.bump_rev(cur, str(name))
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        await self._run(_add)

    async def remove(self, name: I | str, origin: I | str, label: I | str, target_or_value,
                     *, kind: str) -> None:
        def _remove(conn):
            cur = conn.cursor()
            if _remove_blocking(cur, str(name), str(origin), str(label), target_or_value, kind=kind):
                rel.bump_rev(cur, str(name))
            conn.commit()

        await self._run(_remove)

    # --- SearchStore ------------------------------------------------------------------

    async def search(self, name: I | str, query: str, *, labels=None, types=None, limit=None,
                     min_score: float = DEFAULT_MIN_SCORE, per_node: bool = True, normalize=None,
                     similarity=None) -> list:
        rows = await self._run(_search_candidates_blocking, str(name),
                               None if labels is None else [str(x) for x in labels],
                               None if types is None else [str(t) for t in types])
        cands = ((I(nid), I(lbl), value, None, None) for nid, lbl, value in rows)
        hits = score_candidates(query, cands, min_score=min_score, normalize=normalize or query_normalize,
                                similarity=similarity)
        return rank(hits, per_node=per_node, limit=limit)

    async def nodes_by_type(self, name: I | str, type_iri: I | str):
        def _nodes(conn):
            return [r[0] for r in conn.execute(
                'SELECT i.id FROM onya_node_type nt'
                ' JOIN onya_node n ON n.node_pk = nt.node_pk'
                ' JOIN onya_ident i ON i.ident_pk = n.ident_pk'
                ' JOIN onya_graph g ON g.graph_pk = i.graph_pk'
                ' WHERE g.name = ? AND nt.type_iri = ? ORDER BY i.id',
                (str(name), str(type_iri)))]

        for nid in await self._run(_nodes):
            yield I(nid)


# --- blocking query/reconstruction helpers ------------------------------------------

def _graph_pk(cur, name: str):
    cur.execute('SELECT graph_pk FROM onya_graph WHERE name = ?', (name,))
    row = cur.fetchone()
    return row[0] if row else None


def _build_graph(cur, gpk: int, node_idents: set[int] | None = None) -> graph:
    '''
    Reconstruct a graph from its relational rows. When ``node_idents`` is given, only those
    node idents are materialized as full nodes; edge targets outside the set become bare
    (dangling) nodes, exactly as the parser represents an undescribed target.
    '''
    # One graph: nothing to fold, no clash possible. (Read first — `cur` is reused below, and a
    # query issued between an execute and its fetchall would discard the pending rows.)
    g = graph(prefixes=rel.read_prefixes(cur, gpk))

    # idents: ident_pk -> id
    cur.execute('SELECT ident_pk, id FROM onya_ident WHERE graph_pk = ?', (gpk,))
    id_by_ipk = {ipk: idv for ipk, idv in cur.fetchall()}

    # nodes (node_pk -> id) and their types
    cur.execute(
        'SELECT n.node_pk, n.ident_pk FROM onya_node n'
        ' JOIN onya_ident i ON i.ident_pk = n.ident_pk WHERE i.graph_pk = ?',
        (gpk,),
    )
    node_rows = cur.fetchall()
    id_by_npk: dict[int, str] = {}
    wanted_npks: set[int] = set()
    for npk, ipk in node_rows:
        if node_idents is not None and ipk not in node_idents:
            continue
        nid = id_by_ipk[ipk]
        id_by_npk[npk] = nid
        wanted_npks.add(npk)
        if nid not in g.nodes:
            g.node(I(nid))
    # one query for every node's types, not one per node
    cur.execute(
        'SELECT nt.node_pk, nt.type_iri FROM onya_node_type nt'
        ' JOIN onya_node n ON n.node_pk = nt.node_pk'
        ' JOIN onya_ident i ON i.ident_pk = n.ident_pk WHERE i.graph_pk = ?',
        (gpk,),
    )
    for npk, t in cur.fetchall():
        if npk in wanted_npks:
            g[I(id_by_npk[npk])].types.add(I(t))

    # assertions in pk order (parents precede children, matching the write path)
    if node_idents is None:
        cur.execute(
            'SELECT assertion_pk, kind, origin_node, origin_assertion, label, target_ident,'
            ' value, ident_pk, interp FROM onya_assertion WHERE graph_pk = ? ORDER BY assertion_pk',
            (gpk,),
        )
    else:
        # scope to assertions whose top-level origin node is in the wanted set (children follow
        # via origin_assertion, which appears later in pk order)
        cur.execute(
            'SELECT assertion_pk, kind, origin_node, origin_assertion, label, target_ident,'
            ' value, ident_pk, interp FROM onya_assertion WHERE graph_pk = ? ORDER BY assertion_pk',
            (gpk,),
        )
    obj_by_apk: dict[int, object] = {}
    pending_edges: list[tuple[object, int]] = []
    for (apk, kind, onode, oassert, label, tident, value, ident_pk, interp) in cur.fetchall():
        if onode is not None:
            if node_idents is not None and onode not in wanted_npks:
                continue
            origin = g[I(id_by_npk[onode])]
        else:
            origin = obj_by_apk.get(oassert)
            if origin is None:  # parent filtered out (subgraph scope) — skip descendant
                continue
        if kind == 'P':
            obj = origin.add_property(I(label), value)
        else:
            obj = origin.add_edge(I(label), None)
            pending_edges.append((obj, tident))
        if interp is not None:
            obj.interp = I(interp)
        if ident_pk is not None:
            g.register_assertion_id(I(id_by_ipk[ident_pk]), obj)
        obj_by_apk[apk] = obj

    # resolve edge targets: identified assertion, existing node, else a bare (dangling) node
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


def _annotations(cur, assertion_pk: int) -> dict:
    '''Direct child properties of an assertion, as a ``{label: value}`` dict (match() shape).'''
    cur.execute(
        'SELECT label, value FROM onya_assertion'
        " WHERE origin_assertion = ? AND kind = 'P'",
        (assertion_pk,),
    )
    return {I(label): value for label, value in cur.fetchall()}


def _nested_prop_values(cur, apk: int, label: str) -> list:
    '''
    Every property value at ANY nesting depth under ``apk`` sharing ``label`` -- what
    ``where=`` actually needs to search (see ``rel.where_matches_values``): `@confidence`
    nests under `@method`, itself nested under the matched assertion, so a direct-children
    search (``_annotations``) would silently never find it. One recursive-CTE round trip
    per candidate row, not a client-side walk.
    '''
    cur.execute(
        '''
        WITH RECURSIVE descendants(apk) AS (
            SELECT assertion_pk FROM onya_assertion WHERE origin_assertion = ?
            UNION ALL
            SELECT a.assertion_pk FROM onya_assertion a
            JOIN descendants d ON a.origin_assertion = d.apk
        )
        SELECT value FROM onya_assertion
        WHERE assertion_pk IN (SELECT apk FROM descendants) AND label = ? AND kind = 'P'
        ''',
        (apk, label),
    )
    return [r[0] for r in cur.fetchall()]


def _match_blocking(conn, name: str, origin: str | None, label: str | None, where,
                    target: str | None = None) -> list:
    cur = conn.cursor()
    gpk = _graph_pk(cur, name)
    if gpk is None:
        return []
    sql = (
        'SELECT a.assertion_pk, a.kind, a.label, a.value, ti.id, i.id'
        ' FROM onya_assertion a'
        ' JOIN onya_node n ON n.node_pk = a.origin_node'
        ' JOIN onya_ident i ON i.ident_pk = n.ident_pk'
        ' LEFT JOIN onya_ident ti ON ti.ident_pk = a.target_ident'
        ' WHERE a.graph_pk = ?'
    )
    params: list = [gpk]
    if origin is not None:
        sql += ' AND i.id = ?'
        params.append(origin)
    if label is not None:
        sql += ' AND a.label = ?'
        params.append(label)
    if target is not None:
        sql += " AND a.kind = 'E' AND ti.id = ?"
        params.append(target)
    cur.execute(sql, params)
    out: list = []
    while True:
        batch = cur.fetchmany(_BATCH)
        if not batch:
            break
        for (apk, kind, lbl, value, target_id, origin_id) in batch:
            if where is not None and not rel.where_matches_values(
                    _nested_prop_values(cur, apk, str(where[0])), where):
                continue
            target = value if kind == 'P' else I(target_id)
            annotations = _annotations(cur, apk)
            out.append((I(origin_id), I(lbl), target, annotations))
    return out


def _search_candidates_blocking(conn, name: str, labels: list[str] | None, types: list[str] | None) -> list:
    '''
    First-level node properties that ``search`` should score: ``labels`` if given, else those
    whose interp is absent or ``text`` (``SearchStore`` contract), restricted to nodes carrying
    one of ``types`` if given. Returns ``(node_id, label, value)`` rows.
    '''
    cur = conn.cursor()
    gpk = _graph_pk(cur, name)
    if gpk is None:
        return []
    sql = (
        'SELECT i.id, a.label, a.value FROM onya_assertion a'
        ' JOIN onya_node n ON n.node_pk = a.origin_node'
        ' JOIN onya_ident i ON i.ident_pk = n.ident_pk'
        " WHERE a.graph_pk = ? AND a.kind = 'P'"
    )
    params: list = [gpk]
    if labels is not None:
        sql += f' AND a.label IN ({",".join("?" * len(labels))})'
        params += labels
    else:
        sql += ' AND (a.interp IS NULL OR a.interp = ?)'
        params.append(str(rel.TEXT_INTERP))
    if types is not None:
        sql += (' AND EXISTS (SELECT 1 FROM onya_node_type nt WHERE nt.node_pk = a.origin_node'
                f' AND nt.type_iri IN ({",".join("?" * len(types))}))')
        params += types
    cur.execute(sql, params)
    return cur.fetchall()


# --- OverlayReadStore (read-time union/scoped access across named graphs) -----------

def _resolve_graph_pks(conn, names: list[str]) -> list[int]:
    if not names:
        raise ValueError('union()/match_across()/subgraph_across() need at least one name')
    cur = conn.cursor()
    gpks = []
    for name in names:
        gpk = _graph_pk(cur, name)
        if gpk is None:
            raise KeyError(name)
        gpks.append(gpk)
    return gpks


def _fetch_union_rows(cur, gpks: list[int]):
    placeholders = ','.join('?' * len(gpks))
    cur.execute(f'SELECT ident_pk, id FROM onya_ident WHERE graph_pk IN ({placeholders})', gpks)
    idents = cur.fetchall()
    cur.execute(
        f'SELECT n.node_pk, n.ident_pk FROM onya_node n'
        f' JOIN onya_ident i ON i.ident_pk = n.ident_pk WHERE i.graph_pk IN ({placeholders})', gpks)
    nodes = cur.fetchall()
    cur.execute(
        f'SELECT nt.node_pk, nt.type_iri FROM onya_node_type nt'
        f' JOIN onya_node n ON n.node_pk = nt.node_pk'
        f' JOIN onya_ident i ON i.ident_pk = n.ident_pk WHERE i.graph_pk IN ({placeholders})', gpks)
    node_types = cur.fetchall()
    cur.execute(
        f'SELECT assertion_pk, kind, origin_node, origin_assertion, label, target_ident,'
        f' value, ident_pk, interp FROM onya_assertion WHERE graph_pk IN ({placeholders})'
        f' ORDER BY assertion_pk', gpks)
    assertions = cur.fetchall()
    return idents, nodes, node_types, assertions


def _union_blocking(conn, gpks: list[int]) -> graph:
    cur = conn.cursor()
    return rel.build_union(*_fetch_union_rows(cur, gpks))


def _match_across_blocking(conn, gpks: list[int], origin: str | None, label: str | None, where) -> list:
    '''
    Built over ``select()`` rather than ``match()`` so ``where=`` can walk each candidate's
    own nested properties recursively (``rel.where_matches_object``) -- ``match()``'s tuple
    projection only exposes direct-child annotations, which would silently miss e.g.
    `@confidence` nested under `@method` (see ``AssertionStore.match``'s docstring).
    '''
    cur = conn.cursor()
    g = rel.build_union(*_fetch_union_rows(cur, gpks))
    out = []
    for a in g.select(origin=I(origin) if origin is not None else None,
                      label=I(label) if label is not None else None):
        if not rel.where_matches_object(a, where):
            continue
        target = a.target.id if isinstance(a, edge) else a.value
        annotations = {p.label: p.value for p in a.properties}
        out.append((a.origin.id, a.label, target, annotations))
    return out


def _subgraph_across_blocking(conn, gpks: list[int], root_ids: set[str], hops: int) -> graph:
    cur = conn.cursor()
    g = rel.build_union(*_fetch_union_rows(cur, gpks))
    return rel.extract_subgraph(g, root_ids, hops)


def _fetch_overlay_rows(cur, gpk_to_name: dict[int, str]):
    '''Like ``_fetch_union_rows``, but the assertion rows carry each row's source graph name
    (``build_overlay`` needs it for `key()`; ``build_union`` never does).'''
    gpks = list(gpk_to_name)
    placeholders = ','.join('?' * len(gpks))
    cur.execute(f'SELECT ident_pk, id FROM onya_ident WHERE graph_pk IN ({placeholders})', gpks)
    idents = cur.fetchall()
    cur.execute(
        f'SELECT n.node_pk, n.ident_pk FROM onya_node n'
        f' JOIN onya_ident i ON i.ident_pk = n.ident_pk WHERE i.graph_pk IN ({placeholders})', gpks)
    nodes = cur.fetchall()
    cur.execute(
        f'SELECT nt.node_pk, nt.type_iri FROM onya_node_type nt'
        f' JOIN onya_node n ON n.node_pk = nt.node_pk'
        f' JOIN onya_ident i ON i.ident_pk = n.ident_pk WHERE i.graph_pk IN ({placeholders})', gpks)
    node_types = cur.fetchall()
    cur.execute(
        f'SELECT assertion_pk, graph_pk, kind, origin_node, origin_assertion, label, target_ident,'
        f' value, ident_pk, interp FROM onya_assertion WHERE graph_pk IN ({placeholders})'
        f' ORDER BY assertion_pk', gpks)
    assertions = [
        (apk, gpk_to_name[gpk], kind, onode, oassert, label, tident, value, ident_pk, interp)
        for (apk, gpk, kind, onode, oassert, label, tident, value, ident_pk, interp) in cur.fetchall()
    ]
    return idents, nodes, node_types, assertions


def _overlay_blocking(conn, gpk_to_name: dict[int, str], is_single, key):
    cur = conn.cursor()
    idents, nodes, node_types, assertions = _fetch_overlay_rows(cur, gpk_to_name)
    return rel.build_overlay(idents, nodes, node_types, assertions, is_single=is_single, key=key)


def _subgraph_blocking(conn, name: str, root_ids: set[str], hops: int) -> graph:
    cur = conn.cursor()
    gpk = _graph_pk(cur, name)
    if gpk is None:
        raise KeyError(name)
    # resolve root ids to node idents
    included: set[int] = set()
    frontier: set[int] = set()
    for rid in root_ids:
        cur.execute('SELECT ident_pk FROM onya_ident WHERE graph_pk = ? AND id = ?', (gpk, rid))
        row = cur.fetchone()
        if row is not None:
            included.add(row[0])
            frontier.add(row[0])
    for _ in range(max(hops, 0)):
        if not frontier:
            break
        placeholders = ','.join('?' * len(frontier))
        cur.execute(
            f'SELECT DISTINCT target_ident FROM onya_edge_hop WHERE source_ident IN ({placeholders})',
            tuple(frontier),
        )
        targets = {r[0] for r in cur.fetchall()}
        frontier = targets - included
        included |= frontier
    return _build_graph(cur, gpk, node_idents=included)


# --- single-assertion add/remove (AssertionStore) -----------------------------------

def _add_blocking(cur, name, origin, label, target_or_value, *, kind, interp, id_):
    rel.ensure_schema(cur, SQLITE)
    gpk = rel._get_or_create_graph(cur, name)
    o_ipk = rel._get_or_create_ident(cur, gpk, origin)
    o_npk = rel._get_or_create_node(cur, o_ipk)
    payload = str(target_or_value)
    sk = rel.skeleton_hash(kind, origin, label, payload)
    target_ident = rel._get_or_create_ident(cur, gpk, payload) if kind == 'E' else None
    rec = rel.ARecord(obj=object(), parent=None, kind=kind, label=label,
                      target_id=payload if kind == 'E' else None,
                      value=None if kind == 'E' else payload, interp=interp,
                      explicit_id=id_, skeleton=sk)
    if id_ is not None:
        rel._put_identified(cur, gpk, rec, o_npk, None, target_ident,
                            lambda idv: rel._get_or_create_ident(cur, gpk, idv), o_ipk)
    else:
        rel._put_anonymous(cur, gpk, rec, o_npk, None, target_ident, o_ipk)


def _remove_blocking(cur, name, origin, label, target_or_value, *, kind):
    gpk = _graph_pk(cur, name)
    if gpk is None:
        return False
    payload = str(target_or_value)
    sk = rel.skeleton_hash(kind, str(origin), str(label), payload)
    cur.execute(
        'DELETE FROM onya_assertion WHERE graph_pk = ? AND skeleton_hash = ? AND ident_pk IS NULL',
        (gpk, sk),
    )
    return True  # the graph exists: this was a write, whether or not the assertion was there
